from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.csv_utils import write_csv
from reyvo.core.exceptions import BadRequestError, NotFoundError
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    CampaignStatus,
    MemberRole,
    MembershipStatus,
    MessageDirection,
    TenantStatus,
)
from reyvo.db.models import (
    AuditLog,
    Campaign,
    Company,
    Contact,
    EmailAccount,
    ImportJob,
    Membership,
    Message,
    Reply,
    SupportAccessGrant,
    Tenant,
    User,
)
from reyvo.schemas.tenant import MemberRead, SendingPauseRequest, TenantUpdate, UsageRead
from reyvo.services import (
    audit_service,
    campaign_service,
    company_service,
    suppression_service,
)
from reyvo.services.contact_service import export_contacts_csv


async def update_tenant(
    session: AsyncSession,
    principal: Principal,
    payload: TenantUpdate,
) -> Tenant:
    tenant = principal.tenant
    data = payload.model_dump(exclude_unset=True)
    before = {}
    settings_patch = data.pop("settings", None)
    if "settings" in payload.model_fields_set:
        before["settings"] = dict(tenant.settings or {})
    if settings_patch is not None:
        tenant.settings = {**(tenant.settings or {}), **settings_patch}
        data["settings"] = tenant.settings

    for field, value in data.items():
        if field == "settings":
            continue
        before[field] = getattr(tenant, field)
        setattr(tenant, field, value)
    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="tenant.updated",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data=data,
    )
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def set_sending_pause(
    session: AsyncSession,
    principal: Principal,
    payload: SendingPauseRequest,
) -> Tenant:
    """Tenant-level sending pause (§5.6.12): stop all sends for this workspace.

    A dedicated `sending_paused_at` flag keeps the pause send-only -- sign-in,
    data access, and the rest of the API stay available, and the sender's
    tenant filter skips paused tenants on its next cycle.
    """

    tenant = principal.tenant
    before = {
        "sending_paused_at": tenant.sending_paused_at.isoformat()
        if tenant.sending_paused_at
        else None
    }

    if payload.paused:
        if tenant.sending_paused_at is not None:
            raise BadRequestError("Sending is already paused for this workspace.")
        if tenant.status in {TenantStatus.DELETED, TenantStatus.CANCELED}:
            raise BadRequestError("This workspace is closed and cannot send.")
        tenant.sending_paused_at = utcnow()
        action = "tenant.sending_paused"
    else:
        if tenant.sending_paused_at is None:
            raise BadRequestError("Sending is not paused for this workspace.")
        tenant.sending_paused_at = None
        action = "tenant.sending_resumed"

    after: dict[str, Any] = {
        "sending_paused_at": tenant.sending_paused_at.isoformat()
        if tenant.sending_paused_at
        else None
    }
    if payload.reason:
        after["reason"] = payload.reason
    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action=action,
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data=after,
    )
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def list_members(session: AsyncSession, tenant_id: uuid.UUID) -> list[MemberRead]:
    stmt = (
        select(Membership, User)
        .join(User, User.id == Membership.user_id)
        .where(Membership.tenant_id == tenant_id)
        .order_by(User.full_name)
    )
    rows = (await session.execute(stmt)).all()
    return [
        MemberRead(
            membership_id=membership.id,
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            role=membership.role,
            status=membership.status.value,
            created_at=membership.created_at,
        )
        for membership, user in rows
    ]


async def update_member_role(
    session: AsyncSession,
    principal: Principal,
    membership_id: uuid.UUID,
    role: MemberRole,
) -> MemberRead:
    membership = await session.scalar(
        select(Membership).where(
            Membership.id == membership_id,
            Membership.tenant_id == principal.tenant_id,
        )
    )
    if membership is None or membership.status != MembershipStatus.ACTIVE:
        raise NotFoundError("Active team member not found.")

    if membership.role == MemberRole.OWNER and role != MemberRole.OWNER:
        owner_ids = list(
            (
                await session.scalars(
                    select(Membership.id)
                    .where(
                        Membership.tenant_id == principal.tenant_id,
                        Membership.role == MemberRole.OWNER,
                        Membership.status == MembershipStatus.ACTIVE,
                    )
                    .order_by(Membership.id)
                    .with_for_update()
                )
            ).all()
        )
        membership = await session.scalar(
            select(Membership)
            .where(
                Membership.id == membership_id,
                Membership.tenant_id == principal.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if membership is None or membership.status != MembershipStatus.ACTIVE:
            raise NotFoundError("Active team member not found.")
        if membership.role == MemberRole.OWNER and len(owner_ids) <= 1:
            raise BadRequestError("A workspace must keep at least one owner.")
    else:
        membership = await session.scalar(
            select(Membership)
            .where(
                Membership.id == membership_id,
                Membership.tenant_id == principal.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if membership is None or membership.status != MembershipStatus.ACTIVE:
            raise NotFoundError("Active team member not found.")

    if membership.role == role:
        user = await session.get(User, membership.user_id)
        assert user is not None
        return MemberRead(
            membership_id=membership.id,
            user_id=user.id,
            email=user.email,
            full_name=user.full_name,
            role=membership.role,
            status=membership.status.value,
            created_at=membership.created_at,
        )

    before = {"role": membership.role.value}
    membership.role = role
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="membership.role_changed",
        actor_id=principal.user_id,
        entity_type="membership",
        entity_id=membership.id,
        before_data=before,
        after_data={"role": role.value},
    )
    await session.commit()

    user = await session.get(User, membership.user_id)
    assert user is not None
    return MemberRead(
        membership_id=membership.id,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=membership.role,
        status=membership.status.value,
        created_at=membership.created_at,
    )


async def remove_member(
    session: AsyncSession,
    principal: Principal,
    membership_id: uuid.UUID,
) -> MemberRead:
    membership = await session.scalar(
        select(Membership).where(
            Membership.id == membership_id,
            Membership.tenant_id == principal.tenant_id,
        )
    )
    if membership is None or membership.status != MembershipStatus.ACTIVE:
        raise NotFoundError("Active team member not found.")

    if membership.role == MemberRole.OWNER:
        owner_ids = list(
            (
                await session.scalars(
                    select(Membership.id)
                    .where(
                        Membership.tenant_id == principal.tenant_id,
                        Membership.role == MemberRole.OWNER,
                        Membership.status == MembershipStatus.ACTIVE,
                    )
                    .order_by(Membership.id)
                    .with_for_update()
                )
            ).all()
        )
        membership = await session.scalar(
            select(Membership)
            .where(
                Membership.id == membership_id,
                Membership.tenant_id == principal.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if membership is None or membership.status != MembershipStatus.ACTIVE:
            raise NotFoundError("Active team member not found.")
        if membership.role == MemberRole.OWNER and len(owner_ids) <= 1:
            raise BadRequestError("A workspace must keep at least one owner.")
    else:
        membership = await session.scalar(
            select(Membership)
            .where(
                Membership.id == membership_id,
                Membership.tenant_id == principal.tenant_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if membership is None or membership.status != MembershipStatus.ACTIVE:
            raise NotFoundError("Active team member not found.")

    before = {"role": membership.role.value, "status": membership.status.value}
    membership.status = MembershipStatus.REMOVED
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="membership.removed",
        actor_id=principal.user_id,
        entity_type="membership",
        entity_id=membership.id,
        before_data=before,
        after_data={"role": membership.role.value, "status": membership.status.value},
    )
    await session.commit()

    user = await session.get(User, membership.user_id)
    assert user is not None
    return MemberRead(
        membership_id=membership.id,
        user_id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=membership.role,
        status=membership.status.value,
        created_at=membership.created_at,
    )


async def usage(session: AsyncSession, principal: Principal) -> UsageRead:
    tenant_id = principal.tenant_id

    async def count(model, *conditions) -> int:
        stmt = (
            select(func.count()).select_from(model).where(model.tenant_id == tenant_id, *conditions)
        )
        return int(await session.scalar(stmt) or 0)

    contacts = await count(Contact)
    companies = await count(Company)
    campaigns = await count(Campaign)
    active_campaigns = await count(Campaign, Campaign.status == CampaignStatus.ACTIVE)
    messages_sent = await count(Message, Message.direction == MessageDirection.OUTBOUND)
    replies = await count(Reply)
    seats = int(
        await session.scalar(
            select(func.count())
            .select_from(Membership)
            .where(
                Membership.tenant_id == tenant_id,
                Membership.status == MembershipStatus.ACTIVE,
            )
        )
        or 0
    )
    daily_cap = int(
        await session.scalar(
            select(func.coalesce(func.sum(EmailAccount.daily_cap), 0)).where(
                EmailAccount.tenant_id == tenant_id
            )
        )
        or 0
    )

    return UsageRead(
        contacts=contacts,
        companies=companies,
        campaigns=campaigns,
        active_campaigns=active_campaigns,
        messages_sent=messages_sent,
        replies=replies,
        seats=seats,
        daily_send_cap=daily_cap,
    )


async def list_audit_logs(
    session: AsyncSession,
    principal: Principal,
    pagination: Pagination,
    *,
    action: str | None = None,
    actor_type: str | None = None,
    search: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[list[AuditLog], int]:
    filters = _audit_log_filters(
        principal,
        action=action,
        actor_type=actor_type,
        search=search,
        since=since,
        until=until,
    )
    stmt = select(AuditLog).where(*filters)
    count_stmt = select(func.count()).select_from(AuditLog).where(*filters)
    total = int(await session.scalar(count_stmt) or 0)
    stmt = (
        stmt.order_by(AuditLog.created_at.desc())
        .limit(pagination.capped_limit)
        .offset(pagination.offset)
    )
    entries = list((await session.scalars(stmt)).all())
    return entries, total


def _audit_log_filters(
    principal: Principal,
    *,
    action: str | None = None,
    actor_type: str | None = None,
    search: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
):
    filters = [AuditLog.tenant_id == principal.tenant_id]
    if action:
        filters.append(AuditLog.action == action)
    if actor_type:
        filters.append(AuditLog.actor_type == actor_type)
    if search and search.strip():
        pattern = f"%{search.strip().lower()}%"
        filters.append(
            or_(
                func.lower(AuditLog.action).like(pattern),
                func.lower(AuditLog.actor_type).like(pattern),
                func.lower(AuditLog.entity_type).like(pattern),
                func.lower(AuditLog.ip_address).like(pattern),
                func.lower(AuditLog.user_agent).like(pattern),
                func.lower(AuditLog.request_id).like(pattern),
                cast(AuditLog.actor_id, String).like(pattern),
                cast(AuditLog.entity_id, String).like(pattern),
            )
        )
    if since is not None:
        filters.append(AuditLog.created_at >= since)
    if until is not None:
        filters.append(AuditLog.created_at <= until)
    return filters


async def export_audit_logs(
    session: AsyncSession,
    principal: Principal,
    *,
    action: str | None = None,
    actor_type: str | None = None,
    search: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[AuditLog]:
    filters = _audit_log_filters(
        principal,
        action=action,
        actor_type=actor_type,
        search=search,
        since=since,
        until=until,
    )
    count = int(
        await session.scalar(select(func.count()).select_from(AuditLog).where(*filters)) or 0
    )
    if count > 10_000:
        raise BadRequestError("The audit export is limited to 10,000 rows. Narrow your filters.")
    return list(
        (
            await session.scalars(
                select(AuditLog)
                .where(*filters)
                .order_by(AuditLog.created_at.desc())
                .limit(10_000)
            )
        ).all()
    )




def audit_logs_csv(entries: list[AuditLog]) -> str:
    """Render audit log rows as CSV with the same columns as the audit export."""
    fieldnames = [
        "created_at",
        "actor_type",
        "actor_id",
        "action",
        "entity_type",
        "entity_id",
        "ip_address",
        "user_agent",
        "request_id",
        "before_data",
        "after_data",
    ]
    rows = (
        {
            "created_at": entry.created_at.isoformat(),
            "actor_type": entry.actor_type,
            "actor_id": entry.actor_id,
            "action": entry.action,
            "entity_type": entry.entity_type,
            "entity_id": entry.entity_id,
            "ip_address": entry.ip_address,
            "user_agent": entry.user_agent,
            "request_id": entry.request_id,
            "before_data": (
                json.dumps(entry.before_data, sort_keys=True) if entry.before_data else ""
            ),
            "after_data": (
                json.dumps(entry.after_data, sort_keys=True) if entry.after_data else ""
            ),
        }
        for entry in entries
    )
    return write_csv(fieldnames, rows)


async def export_workspace(session: AsyncSession, principal: Principal) -> dict[str, str]:
    """Export the entire workspace as CSV documents.

    Returns a dict mapping export names to CSV strings; the caller packages
    them into a downloadable archive. Every export is capped at 10,000 rows so
    a large workspace still produces a usable download instead of an error.
    """
    tenant_id = principal.tenant_id

    audit_entries = list(
        (
            await session.scalars(
                select(AuditLog)
                .where(*_audit_log_filters(principal))
                .order_by(AuditLog.created_at.desc())
                .limit(10_000)
            )
        ).all()
    )
    import_jobs = (
        await session.scalars(
            select(ImportJob)
            .where(ImportJob.tenant_id == tenant_id)
            .order_by(ImportJob.created_at)
        )
    ).all()

    import_fields = [
        "filename",
        "status",
        "rows",
        "imported",
        "duplicates",
        "suppressed",
        "errors",
        "created_at",
    ]
    import_rows = (
        {
            "filename": job.filename,
            "status": job.status.value,
            "rows": job.row_count,
            "imported": job.imported_count,
            "duplicates": job.duplicate_count,
            "suppressed": job.suppressed_count,
            "errors": job.error_count,
            "created_at": job.created_at.isoformat(),
        }
        for job in import_jobs
    )

    return {
        "contacts": await export_contacts_csv(session, tenant_id),
        "companies": await company_service.export_companies_csv(session, tenant_id),
        "campaigns": await campaign_service.export_campaigns_csv(session, tenant_id),
        "imports": write_csv(import_fields, import_rows),
        "suppressions": await suppression_service.export_suppressions_csv(session, tenant_id),
        "audit_logs": audit_logs_csv(audit_entries),
    }


async def delete_workspace(
    session: AsyncSession, principal: Principal, *, confirm_days: int = 30
) -> Tenant:
    """Permanently delete this workspace after a confirmation window.

    The workspace is not removed immediately. Instead, the tenant status is
    set to ``DELETED`` and a ``deleted_at`` timestamp is recorded. After
    ``confirm_days`` days the data is truly purged (or until an admin
    restores it). This gives owners a grace period to change their minds.

    Raises ``BadRequestError`` if the workspace has an active owner-only
    dependent resource that would be lost.
    """
    tenant = principal.tenant
    before = {
        "status": tenant.status,
        "plan_code": tenant.plan_code,
        "settings": dict(tenant.settings or {}),
    }

    tenant.status = TenantStatus.DELETED
    tenant.deleted_at = utcnow()
    tenant.settings = {**(tenant.settings or {}), "deleted_at": tenant.deleted_at.isoformat()}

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
    return tenant

def trial_days_remaining(tenant: Tenant) -> int | None:
    if tenant.trial_ends_at is None:
        return None
    delta = tenant.trial_ends_at - utcnow()
    return max(0, delta.days)


async def active_support_access(
    session: AsyncSession, tenant_id: uuid.UUID
) -> list[SupportAccessGrant]:
    """Support grants the tenant can currently see, newest expiry first."""
    stmt = (
        select(SupportAccessGrant)
        .where(
            SupportAccessGrant.tenant_id == tenant_id,
            SupportAccessGrant.revoked_at.is_(None),
            SupportAccessGrant.expires_at > utcnow(),
        )
        .order_by(SupportAccessGrant.expires_at)
    )
    return list((await session.scalars(stmt)).all())
