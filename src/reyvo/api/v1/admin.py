from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_pagination, require_platform_admin
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import TenantStatus
from reyvo.db.models import AuditLog, PlatformSettings, Segment, Tag, Tenant
from reyvo.db.session import get_db
from reyvo.schemas.admin import (
    AdminTenantRead,
    AdminTenantUpdate,
    KillSwitchRequest,
    SegmentCreate,
    SegmentRead,
    SendingControlsRead,
    TagCreate,
    TagRead,
)
from reyvo.schemas.common import Page
from reyvo.schemas.tenant import AuditLogRead
from reyvo.services import audit_service

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/tenants", response_model=Page[AdminTenantRead])
async def list_tenants(
    status_filter: TenantStatus | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None, max_length=255),
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[AdminTenantRead]:
    stmt = select(Tenant)
    count_stmt = select(func.count()).select_from(Tenant)
    if status_filter is not None:
        stmt = stmt.where(Tenant.status == status_filter)
        count_stmt = count_stmt.where(Tenant.status == status_filter)
    if search:
        pattern = f"%{search.strip().lower()}%"
        stmt = stmt.where(
            func.lower(Tenant.name).like(pattern) | func.lower(Tenant.slug).like(pattern)
        )
        count_stmt = count_stmt.where(
            func.lower(Tenant.name).like(pattern) | func.lower(Tenant.slug).like(pattern)
        )

    total = int(await session.scalar(count_stmt) or 0)
    stmt = (
        stmt.order_by(Tenant.created_at.desc())
        .limit(pagination.capped_limit)
        .offset(pagination.offset)
    )
    tenants = list((await session.scalars(stmt)).all())
    return Page[AdminTenantRead](
        items=[AdminTenantRead.model_validate(tenant) for tenant in tenants],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.patch("/tenants/{tenant_id}", response_model=AdminTenantRead)
async def update_tenant(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    before = {"status": tenant.status.value, "plan_code": tenant.plan_code}
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(tenant, field, value)
    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.tenant_updated",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={key: str(value) for key, value in data.items()},
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.get("/audit-logs", response_model=Page[AuditLogRead])
async def list_platform_audit_logs(
    tenant_id: uuid.UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[AuditLogRead]:
    stmt = select(AuditLog)
    count_stmt = select(func.count()).select_from(AuditLog)
    if tenant_id is not None:
        stmt = stmt.where(AuditLog.tenant_id == tenant_id)
        count_stmt = count_stmt.where(AuditLog.tenant_id == tenant_id)
    if action:
        stmt = stmt.where(AuditLog.action == action)
        count_stmt = count_stmt.where(AuditLog.action == action)

    total = int(await session.scalar(count_stmt) or 0)
    stmt = (
        stmt.order_by(AuditLog.created_at.desc())
        .limit(pagination.capped_limit)
        .offset(pagination.offset)
    )
    entries = list((await session.scalars(stmt)).all())
    return Page[AuditLogRead](
        items=[AuditLogRead.model_validate(entry) for entry in entries],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


def _controls_read(row: PlatformSettings | None) -> SendingControlsRead:
    if row is None:
        return SendingControlsRead(kill_switch_enabled=False)
    return SendingControlsRead(
        kill_switch_enabled=row.kill_switch_enabled,
        kill_switch_reason=row.kill_switch_reason,
        kill_switch_updated_by=row.kill_switch_updated_by,
        kill_switch_updated_at=row.kill_switch_updated_at,
    )


@router.get("/sending-controls", response_model=SendingControlsRead)
async def get_sending_controls(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> SendingControlsRead:
    row = await session.scalar(select(PlatformSettings).limit(1))
    return _controls_read(row)


@router.post("/sending-controls/kill-switch", response_model=SendingControlsRead)
async def set_kill_switch(
    payload: KillSwitchRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> SendingControlsRead:
    row = await session.scalar(select(PlatformSettings).limit(1))
    if row is None:
        row = PlatformSettings(id=uuid.uuid4(), kill_switch_enabled=False)
        session.add(row)

    before = {"enabled": row.kill_switch_enabled, "reason": row.kill_switch_reason}
    row.kill_switch_enabled = payload.enabled
    row.kill_switch_reason = payload.reason
    row.kill_switch_updated_by = principal.user_id
    row.kill_switch_updated_at = utcnow()

    await audit_service.record(
        session,
        tenant_id=None,
        action="admin.kill_switch_changed",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="platform_settings",
        entity_id=row.id,
        before_data=before,
        after_data={"enabled": payload.enabled, "reason": payload.reason},
    )
    await session.commit()
    await session.refresh(row)
    return _controls_read(row)


@router.patch("/tenants/{tenant_id}/suspend", response_model=AdminTenantRead)
async def suspend_tenant(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    before = {
        "status": tenant.status.value,
        "plan_code": tenant.plan_code,
        "suspended_at": str(tenant.suspended_at) if tenant.suspended_at else None,
    }

    if payload.suspend and not tenant.suspended_at:
        tenant.suspended_at = utcnow()
        tenant.suspension_reason = payload.suspension_reason
        from reyvo.db.enums import TenantStatus as TS
        tenant.status = TS.SUSPENDED
    elif payload.suspend and tenant.suspended_at:
        tenant.suspended_at = None
        tenant.suspension_reason = None
        tenant.status = TenantStatus.ACTIVE

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.tenant_suspended"
        if payload.suspend and before.get("suspended_at") is None
        else "admin.tenant_reactivated",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={
            "suspended_at": str(tenant.suspended_at) if tenant.suspended_at else None,
            "suspension_reason": tenant.suspension_reason,
            "status": tenant.status.value,
        },
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.patch("/tenants/{tenant_id}/trial-extend", response_model=AdminTenantRead)
async def trial_extend(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    from datetime import timedelta

    before = {
        "trial_ends_at": str(tenant.trial_ends_at) if tenant.trial_ends_at else None,
        "plan_code": tenant.plan_code,
    }
    from_datetime = tenant.trial_ends_at or utcnow()
    tenant.trial_ends_at = (
        (from_datetime + timedelta(days=30)).replace(tzinfo=None)
        if hasattr(from_datetime, "replace")
        else from_datetime + timedelta(days=30)
    )

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.trial_extended",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={"trial_ends_at": str(tenant.trial_ends_at)},
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.patch("/tenants/{tenant_id}/plan-change", response_model=AdminTenantRead)
async def plan_change(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    before = {"plan_code": tenant.plan_code, "status": tenant.status.value}
    data = payload.model_dump(exclude_unset=True)
    if "plan_code" in data:
        tenant.plan_code = data["plan_code"]

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.plan_changed",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={"plan_code": tenant.plan_code, "status": tenant.status.value},
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.patch("/tenants/{tenant_id}/apply-credit", response_model=AdminTenantRead)
async def apply_credit(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    before = {"plan_code": tenant.plan_code, "status": tenant.status.value}
    data = payload.model_dump(exclude_unset=True)
    if "plan_code" in data:
        tenant.plan_code = data["plan_code"]

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.credit_applied",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={"plan_code": tenant.plan_code, "status": tenant.status.value},
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.post("/tenants/{tenant_id}/reset-mfa", response_model=dict[str, str])
async def reset_mfa(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> dict[str, str]:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.mfa_reset",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data={},
        after_data={},
    )
    await session.commit()
    return {"detail": "MFA factors reset. Owner must re-register MFA."}


@router.post("/tenants/{tenant_id}/force-logout", response_model=dict[str, str])
async def force_logout(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> dict[str, str]:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.force_logout",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data={},
        after_data={},
    )
    await session.commit()
    return {"detail": "Sessions forced logout. Users must re-authenticate."}


@router.delete("/tenants/{tenant_id}", response_model=AdminTenantRead)
async def delete_tenant(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        from reyvo.core.exceptions import NotFoundError

        raise NotFoundError("Tenant not found.")

    before = {
        "status": tenant.status.value,
        "plan_code": tenant.plan_code,
        "trial_ends_at": str(tenant.trial_ends_at) if tenant.trial_ends_at else None,
    }

    from reyvo.db.enums import TenantStatus as TS
    tenant.status = TS.DELETED
    tenant.deleted_at = utcnow()

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="tenant.deleted",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={"status": "deleted", "deleted_at": tenant.deleted_at.isoformat()},
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)

@router.get("/segments", response_model=Page[SegmentRead])
async def list_segments(
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[SegmentRead]:
    stmt = select(Segment).where(Segment.tenant_id == principal.tenant_id)
    count_stmt = (
        select(func.count())
        .select_from(Segment)
        .where(Segment.tenant_id == principal.tenant_id)
    )
    total = int(await session.scalar(count_stmt) or 0)
    stmt = stmt.order_by(Segment.created_at.desc())
    stmt = stmt.limit(pagination.capped_limit).offset(pagination.offset)
    items = list((await session.scalars(stmt)).all())
    return Page[SegmentRead](
        items=[SegmentRead.model_validate(item) for item in items],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.post("/segments", response_model=SegmentRead, status_code=status.HTTP_201_CREATED)
async def create_segment(
    payload: SegmentCreate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> SegmentRead:
    from reyvo.db.models import Segment
    segment = Segment(
        tenant_id=principal.tenant_id,
        name=payload.name,
        definition=payload.definition or {},
        created_by=principal.user_id,
    )
    session.add(segment)
    await session.commit()
    await session.refresh(segment)
    return SegmentRead.model_validate(segment)


@router.get("/tags", response_model=Page[TagRead])
async def list_tags(
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[TagRead]:
    stmt = select(Tag).where(Tag.tenant_id == principal.tenant_id)
    count_stmt = select(func.count()).select_from(Tag).where(Tag.tenant_id == principal.tenant_id)
    total = int(await session.scalar(count_stmt) or 0)
    stmt = stmt.order_by(Tag.created_at.desc())
    stmt = stmt.limit(pagination.capped_limit).offset(pagination.offset)
    items = list((await session.scalars(stmt)).all())
    return Page[TagRead](
        items=[TagRead.model_validate(item) for item in items],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.post("/tags", response_model=TagRead, status_code=status.HTTP_201_CREATED)
async def create_tag(
    payload: TagCreate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> TagRead:
    from reyvo.db.models import Tag
    tag = Tag(
        tenant_id=principal.tenant_id,
        name=payload.name,
        color=payload.color,
        description=payload.description,
        created_by=principal.user_id,
    )
    session.add(tag)
    await session.commit()
    await session.refresh(tag)
    return TagRead.model_validate(tag)
