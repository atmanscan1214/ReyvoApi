from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_pagination, require_platform_admin
from reyvo.core.exceptions import ConflictError, NotFoundError
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    CampaignStatus,
    EmailAccountStatus,
    MemberRole,
    MembershipStatus,
    MessageDirection,
    MessageStatus,
    ReplyCategory,
    SuppressionReason,
    TenantStatus,
)
from reyvo.db.models import (
    AuditLog,
    AuthSession,
    Campaign,
    Company,
    Contact,
    EmailAccount,
    Membership,
    Message,
    PlatformSettings,
    Reply,
    Segment,
    Subscription,
    SupportAccessGrant,
    Suppression,
    Tag,
    Tenant,
    User,
)
from reyvo.db.session import get_db
from reyvo.schemas.admin import (
    AdminAbuseRead,
    AdminCreditRequest,
    AdminOverview,
    AdminOverviewTenant,
    AdminTenantOwner,
    AdminTenantProfile,
    AdminTenantRead,
    AdminTenantUpdate,
    AdminTenantUsage,
    KillSwitchRequest,
    SegmentCreate,
    SegmentRead,
    SendingControlsRead,
    SupportAccessCreate,
    SupportAccessRead,
    TagCreate,
    TagRead,
)
from reyvo.schemas.common import Page
from reyvo.schemas.tenant import AuditLogRead
from reyvo.services import audit_service

router = APIRouter(prefix="/admin", tags=["admin"])

# Monthly list prices from the design document (§ pricing tiers). Trial is free.
PLAN_MRR_CENTS = {
    "trial": 0,
    "starter": 29_900,
    "growth": 49_900,
    "scale": 99_900,
}


def _mrr_cents(plan_code: str) -> int:
    return PLAN_MRR_CENTS.get(plan_code, 0)


def _support_access_filter(now: datetime):
    return (
        SupportAccessGrant.revoked_at.is_(None),
        SupportAccessGrant.expires_at > now,
    )


async def _count(
    session: AsyncSession, model, tenant_id: uuid.UUID, *conditions
) -> int:
    stmt = (
        select(func.count())
        .select_from(model)
        .where(model.tenant_id == tenant_id, *conditions)
    )
    return int(await session.scalar(stmt) or 0)


async def _tenant_usage(session: AsyncSession, tenant_id: uuid.UUID) -> AdminTenantUsage:
    return AdminTenantUsage(
        contacts=await _count(session, Contact, tenant_id),
        companies=await _count(session, Company, tenant_id),
        campaigns=await _count(session, Campaign, tenant_id),
        active_campaigns=await _count(
            session, Campaign, tenant_id, Campaign.status == CampaignStatus.ACTIVE
        ),
        messages_sent=await _count(
            session,
            Message,
            tenant_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.SENT,
        ),
        replies=await _count(session, Reply, tenant_id),
        seats=await _count(
            session,
            Membership,
            tenant_id,
            Membership.status == MembershipStatus.ACTIVE,
        ),
        inboxes=await _count(session, EmailAccount, tenant_id),
        connected_inboxes=await _count(
            session,
            EmailAccount,
            tenant_id,
            EmailAccount.status == EmailAccountStatus.CONNECTED,
        ),
    )


async def _tenant_abuse(session: AsyncSession, tenant_id: uuid.UUID) -> AdminAbuseRead:
    hard_bounces = await _count(
        session,
        Suppression,
        tenant_id,
        Suppression.reason == SuppressionReason.HARD_BOUNCE,
    )
    complaints = await _count(
        session,
        Suppression,
        tenant_id,
        Suppression.reason == SuppressionReason.COMPLAINT,
    )
    unsubscribes = await _count(
        session, Reply, tenant_id, Reply.category == ReplyCategory.UNSUBSCRIBE
    )
    sent_messages = await _count(
        session,
        Message,
        tenant_id,
        Message.direction == MessageDirection.OUTBOUND,
        Message.status == MessageStatus.SENT,
    )
    failed_messages = await _count(
        session,
        Message,
        tenant_id,
        Message.direction == MessageDirection.OUTBOUND,
        Message.status == MessageStatus.FAILED,
    )

    attempted = sent_messages + failed_messages
    bounce_rate = round((hard_bounces + complaints) / attempted * 100, 1) if attempted else 0.0
    if complaints >= 3 or bounce_rate >= 5:
        risk = "high"
    elif complaints > 0 or bounce_rate >= 2 or failed_messages >= 25:
        risk = "medium"
    else:
        risk = "low"

    return AdminAbuseRead(
        hard_bounces=hard_bounces,
        complaints=complaints,
        unsubscribes=unsubscribes,
        failed_messages=failed_messages,
        sent_messages=sent_messages,
        bounce_rate=bounce_rate,
        risk=risk,
    )


async def _owner_for_tenant(
    session: AsyncSession, tenant_id: uuid.UUID
) -> AdminTenantOwner | None:
    row = (
        await session.execute(
            select(User.id, User.email, User.full_name)
            .join(Membership, Membership.user_id == User.id)
            .where(
                Membership.tenant_id == tenant_id,
                Membership.role == MemberRole.OWNER,
                Membership.status == MembershipStatus.ACTIVE,
            )
            .order_by(Membership.created_at)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return AdminTenantOwner(id=row[0], email=row[1], full_name=row[2])


async def _support_access_for_tenant(
    session: AsyncSession, tenant_id: uuid.UUID, *, active_only: bool
) -> list[SupportAccessRead]:
    stmt = select(SupportAccessGrant).where(SupportAccessGrant.tenant_id == tenant_id)
    if active_only:
        stmt = stmt.where(*_support_access_filter(utcnow()))
    stmt = stmt.order_by(SupportAccessGrant.granted_at.desc())
    grants = list((await session.scalars(stmt)).all())
    return [SupportAccessRead.model_validate(grant) for grant in grants]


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
        owner_match = Tenant.id.in_(
            select(Membership.tenant_id)
            .join(User, User.id == Membership.user_id)
            .where(
                or_(
                    func.lower(User.email).like(pattern),
                    func.lower(User.full_name).like(pattern),
                )
            )
        )
        condition = or_(
            func.lower(Tenant.name).like(pattern),
            func.lower(Tenant.slug).like(pattern),
            func.lower(Tenant.plan_code).like(pattern),
            owner_match,
        )
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)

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


@router.get("/tenants/{tenant_id}", response_model=AdminTenantProfile)
async def get_tenant_profile(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantProfile:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    subscription = await session.scalar(
        select(Subscription).where(Subscription.tenant_id == tenant.id)
    )
    settings = tenant.settings or {}
    active_grants = await _support_access_for_tenant(session, tenant.id, active_only=True)
    all_grants = await _support_access_for_tenant(session, tenant.id, active_only=False)
    return AdminTenantProfile(
        **AdminTenantRead.model_validate(tenant).model_dump(),
        owner=await _owner_for_tenant(session, tenant.id),
        usage=await _tenant_usage(session, tenant.id),
        abuse=await _tenant_abuse(session, tenant.id),
        mrr_cents=_mrr_cents(tenant.plan_code),
        subscription_status=subscription.status.value if subscription else None,
        current_period_end=subscription.current_period_end if subscription else None,
        credit_balance_cents=int(settings.get("credit_balance_cents") or 0),
        support_access=active_grants,
        support_access_history=all_grants,
    )


@router.get("/overview", response_model=AdminOverview)
async def get_overview(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminOverview:
    now = utcnow()
    tenants = list((await session.scalars(select(Tenant).order_by(Tenant.created_at))).all())

    async def group(model, *conditions) -> dict[uuid.UUID, int]:
        stmt = (
            select(model.tenant_id, func.count())
            .where(model.tenant_id.is_not(None), *conditions)
            .group_by(model.tenant_id)
        )
        return {row[0]: int(row[1]) for row in (await session.execute(stmt)).all()}

    contacts = await group(Contact)
    companies = await group(Company)
    campaigns = await group(Campaign)
    active_campaigns = await group(Campaign, Campaign.status == CampaignStatus.ACTIVE)
    sent_messages = await group(
        Message,
        Message.direction == MessageDirection.OUTBOUND,
        Message.status == MessageStatus.SENT,
    )
    failed_messages = await group(
        Message,
        Message.direction == MessageDirection.OUTBOUND,
        Message.status == MessageStatus.FAILED,
    )
    replies = await group(Reply)
    inboxes = await group(EmailAccount)
    connected_inboxes = await group(
        EmailAccount, EmailAccount.status == EmailAccountStatus.CONNECTED
    )
    paused_inboxes = await group(EmailAccount, EmailAccount.is_paused.is_(True))
    hard_bounces = await group(
        Suppression, Suppression.reason == SuppressionReason.HARD_BOUNCE
    )
    complaints = await group(
        Suppression, Suppression.reason == SuppressionReason.COMPLAINT
    )

    owners: dict[uuid.UUID, str] = {}
    for tenant_id, email in (
        await session.execute(
            select(Membership.tenant_id, User.email)
            .select_from(Membership)
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.role == MemberRole.OWNER,
                Membership.status == MembershipStatus.ACTIVE,
            )
            .order_by(Membership.created_at)
        )
    ).all():
        owners.setdefault(tenant_id, email)

    support_counts = {
        row[0]: int(row[1])
        for row in (
            await session.execute(
                select(SupportAccessGrant.tenant_id, func.count())
                .where(*_support_access_filter(now))
                .group_by(SupportAccessGrant.tenant_id)
            )
        ).all()
    }

    status_counts: dict[str, int] = {}
    risk_counts = {"low": 0, "medium": 0, "high": 0}
    overview_tenants: list[AdminOverviewTenant] = []
    total_contacts = 0
    total_companies = 0
    total_campaigns = 0
    total_active_campaigns = 0
    total_sent = 0
    total_replies = 0
    total_inboxes = 0
    total_connected = 0
    total_paused = 0
    total_mrr = 0

    for tenant in tenants:
        status_key = tenant.status.value
        status_counts[status_key] = status_counts.get(status_key, 0) + 1

        tenant_sent = sent_messages.get(tenant.id, 0)
        tenant_failed = failed_messages.get(tenant.id, 0)
        tenant_hard = hard_bounces.get(tenant.id, 0)
        tenant_complaints = complaints.get(tenant.id, 0)
        attempted = tenant_sent + tenant_failed
        rate = round((tenant_hard + tenant_complaints) / attempted * 100, 1) if attempted else 0.0
        if tenant_complaints >= 3 or rate >= 5:
            risk = "high"
        elif tenant_complaints > 0 or rate >= 2 or tenant_failed >= 25:
            risk = "medium"
        else:
            risk = "low"
        risk_counts[risk] += 1

        if tenant.status not in {TenantStatus.DELETED, TenantStatus.CANCELED}:
            total_mrr += _mrr_cents(tenant.plan_code)

        overview_tenants.append(
            AdminOverviewTenant(
                id=tenant.id,
                name=tenant.name,
                slug=tenant.slug,
                status=tenant.status,
                plan_code=tenant.plan_code,
                owner_email=owners.get(tenant.id),
                contacts=contacts.get(tenant.id, 0),
                campaigns=campaigns.get(tenant.id, 0),
                mrr_cents=_mrr_cents(tenant.plan_code),
                abuse_risk=risk,
                support_access=bool(support_counts.get(tenant.id)),
            )
        )

        total_contacts += contacts.get(tenant.id, 0)
        total_companies += companies.get(tenant.id, 0)
        total_campaigns += campaigns.get(tenant.id, 0)
        total_active_campaigns += active_campaigns.get(tenant.id, 0)
        total_sent += tenant_sent
        total_replies += replies.get(tenant.id, 0)
        total_inboxes += inboxes.get(tenant.id, 0)
        total_connected += connected_inboxes.get(tenant.id, 0)
        total_paused += paused_inboxes.get(tenant.id, 0)

    # Highest risk first, then largest audience, so the console opens on what matters.
    risk_order = {"high": 0, "medium": 1, "low": 2}
    overview_tenants.sort(
        key=lambda item: (risk_order.get(item.abuse_risk, 3), -item.contacts, item.name.lower())
    )

    return AdminOverview(
        tenants_total=len(tenants),
        tenants_by_status=status_counts,
        contacts=total_contacts,
        companies=total_companies,
        campaigns=total_campaigns,
        active_campaigns=total_active_campaigns,
        messages_sent=total_sent,
        replies=total_replies,
        inboxes=total_inboxes,
        connected_inboxes=total_connected,
        paused_inboxes=total_paused,
        mrr_cents=total_mrr,
        active_support_grants=sum(support_counts.values()),
        abuse_risk_counts=risk_counts,
        tenants=overview_tenants[:100],
    )


@router.get("/audit-logs", response_model=Page[AuditLogRead])
async def list_platform_audit_logs(
    tenant_id: uuid.UUID | None = Query(default=None),
    action: str | None = Query(default=None),
    actor_type: str | None = Query(default=None),
    search: str | None = Query(default=None, max_length=255),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[AuditLogRead]:
    conditions = []
    if tenant_id is not None:
        conditions.append(AuditLog.tenant_id == tenant_id)
    if action:
        conditions.append(AuditLog.action == action)
    if actor_type:
        conditions.append(AuditLog.actor_type == actor_type)
    if since is not None:
        conditions.append(AuditLog.created_at >= since)
    if until is not None:
        conditions.append(AuditLog.created_at <= until)
    if search:
        pattern = f"%{search.strip().lower()}%"
        conditions.append(
            or_(
                func.lower(AuditLog.action).like(pattern),
                func.lower(func.coalesce(AuditLog.entity_type, "")).like(pattern),
                func.lower(func.coalesce(AuditLog.user_agent, "")).like(pattern),
                func.lower(func.coalesce(AuditLog.ip_address, "")).like(pattern),
            )
        )

    stmt = select(AuditLog).where(*conditions)
    count_stmt = select(func.count()).select_from(AuditLog).where(*conditions)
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


@router.get("/support-access", response_model=Page[SupportAccessRead])
async def list_support_access(
    active_only: bool = Query(default=False),
    tenant_id: uuid.UUID | None = Query(default=None),
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> Page[SupportAccessRead]:
    conditions = []
    if tenant_id is not None:
        conditions.append(SupportAccessGrant.tenant_id == tenant_id)
    if active_only:
        conditions.extend(_support_access_filter(utcnow()))

    stmt = select(SupportAccessGrant).where(*conditions)
    count_stmt = select(func.count()).select_from(SupportAccessGrant).where(*conditions)
    total = int(await session.scalar(count_stmt) or 0)
    stmt = (
        stmt.order_by(SupportAccessGrant.granted_at.desc())
        .limit(pagination.capped_limit)
        .offset(pagination.offset)
    )
    grants = list((await session.scalars(stmt)).all())
    return Page[SupportAccessRead](
        items=[SupportAccessRead.model_validate(grant) for grant in grants],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.post(
    "/tenants/{tenant_id}/support-access",
    response_model=SupportAccessRead,
    status_code=status.HTTP_201_CREATED,
)
async def grant_support_access(
    tenant_id: uuid.UUID,
    payload: SupportAccessCreate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> SupportAccessRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    # Check for existing active grant to prevent overlapping access
    now = utcnow()
    existing = await session.scalar(
        select(SupportAccessGrant).where(
            SupportAccessGrant.tenant_id == tenant.id,
            SupportAccessGrant.revoked_at.is_(None),
            SupportAccessGrant.expires_at > now,
        )
    )
    if existing:
        raise ConflictError(
            "An active support access grant already exists for this tenant.",
            details={
                "existing_grant_id": str(existing.id),
                "expires_at": existing.expires_at.isoformat(),
            },
        )

    grant = SupportAccessGrant(
        tenant_id=tenant.id,
        granted_by=principal.user_id,
        reason=payload.reason.strip(),
        granted_at=now,
        expires_at=now + timedelta(hours=payload.hours),
    )
    session.add(grant)
    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.support_access_granted",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="support_access_grant",
        entity_id=grant.id,
        after_data={
            "reason": grant.reason,
            "expires_at": grant.expires_at.isoformat(),
        },
    )
    await session.commit()
    await session.refresh(grant)
    return SupportAccessRead.model_validate(grant)


@router.delete("/support-access/{grant_id}", response_model=SupportAccessRead)
async def revoke_support_access(
    grant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> SupportAccessRead:
    grant = await session.get(SupportAccessGrant, grant_id)
    if grant is None:
        raise NotFoundError("Support access grant not found.")

    if grant.revoked_at is None:
        grant.revoked_at = utcnow()
        grant.revoked_by = principal.user_id
        await audit_service.record(
            session,
            tenant_id=grant.tenant_id,
            action="admin.support_access_revoked",
            actor_type="platform_admin",
            actor_id=principal.user_id,
            entity_type="support_access_grant",
            entity_id=grant.id,
            before_data={"expires_at": grant.expires_at.isoformat()},
        )
        await session.commit()
        await session.refresh(grant)
    return SupportAccessRead.model_validate(grant)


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


@router.patch("/tenants/{tenant_id}", response_model=AdminTenantRead)
async def update_tenant(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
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


@router.patch("/tenants/{tenant_id}/suspend", response_model=AdminTenantRead)
async def suspend_tenant(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    before = {
        "status": tenant.status.value,
        "suspended_at": tenant.suspended_at.isoformat() if tenant.suspended_at else None,
    }

    action = "admin.tenant_updated"
    if payload.suspend is True and tenant.suspended_at is None:
        tenant.suspended_at = utcnow()
        tenant.suspension_reason = payload.suspension_reason
        tenant.suspension_by = principal.user_id
        tenant.status = TenantStatus.SUSPENDED
        action = "admin.tenant_suspended"
    elif payload.suspend is False and tenant.suspended_at is not None:
        tenant.clear_suspended_fields()
        tenant.clear_canceled_fields()
        tenant.status = TenantStatus.ACTIVE
        action = "admin.tenant_reactivated"

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action=action,
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={
            "suspended_at": tenant.suspended_at.isoformat() if tenant.suspended_at else None,
            "suspension_reason": tenant.suspension_reason,
            "status": tenant.status.value,
        },
    )
    await session.commit()
    await session.refresh(tenant)
    return AdminTenantRead.model_validate(tenant)


@router.patch("/tenants/{tenant_id}/cancel", response_model=AdminTenantRead)
async def cancel_tenant(
    tenant_id: uuid.UUID,
    payload: AdminTenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    before = {
        "status": tenant.status.value,
        "canceled_at": tenant.canceled_at.isoformat() if tenant.canceled_at else None,
        "cancellation_reason": tenant.cancellation_reason,
    }

    action = "admin.tenant_updated"
    if payload.cancel is True and tenant.canceled_at is None:
        tenant.canceled_at = utcnow()
        tenant.cancellation_reason = payload.cancellation_reason
        tenant.canceled_by = principal.user_id
        tenant.status = TenantStatus.CANCELED
        action = "admin.tenant_canceled"
    elif payload.cancel is False and tenant.canceled_at is not None:
        tenant.clear_canceled_fields()
        tenant.clear_suspended_fields()
        tenant.status = TenantStatus.ACTIVE
        action = "admin.tenant_reactivated"

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action=action,
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={
            "canceled_at": tenant.canceled_at.isoformat() if tenant.canceled_at else None,
            "cancellation_reason": tenant.cancellation_reason,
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
        raise NotFoundError("Tenant not found.")

    before = {
        "trial_ends_at": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else None,
        "plan_code": tenant.plan_code,
    }
    from_datetime = tenant.trial_ends_at or utcnow()
    tenant.trial_ends_at = from_datetime + timedelta(days=30)

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.trial_extended",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data=before,
        after_data={"trial_ends_at": tenant.trial_ends_at.isoformat()},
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
        raise NotFoundError("Tenant not found.")
    if not payload.plan_code:
        from reyvo.core.exceptions import BadRequestError

        raise BadRequestError("Choose a plan to apply.")

    before = {"plan_code": tenant.plan_code, "status": tenant.status.value}
    tenant.plan_code = payload.plan_code
    subscription = await session.scalar(
        select(Subscription).where(Subscription.tenant_id == tenant.id)
    )
    if subscription is not None:
        subscription.plan_code = payload.plan_code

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
    payload: AdminCreditRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    settings = dict(tenant.settings or {})
    before_balance = int(settings.get("credit_balance_cents") or 0)
    credits = list(settings.get("credits") or [])
    credits.append(
        {
            "amount_cents": payload.amount_cents,
            "reason": payload.reason.strip(),
            "applied_at": utcnow().isoformat(),
            "applied_by": str(principal.user_id),
        }
    )
    settings["credit_balance_cents"] = before_balance + payload.amount_cents
    settings["credits"] = credits[-100:]
    tenant.settings = settings

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.credit_applied",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        before_data={"credit_balance_cents": before_balance},
        after_data={
            "credit_balance_cents": settings["credit_balance_cents"],
            "amount_cents": payload.amount_cents,
            "reason": payload.reason.strip(),
        },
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
        raise NotFoundError("Tenant not found.")

    user_ids = select(Membership.user_id).where(
        Membership.tenant_id == tenant.id,
        Membership.role.in_([MemberRole.OWNER, MemberRole.ADMIN]),
        Membership.status == MembershipStatus.ACTIVE,
    )
    users = list((await session.scalars(select(User).where(User.id.in_(user_ids)))).all())
    for user in users:
        user.mfa_secret_enc = None
        user.mfa_enabled_at = None
        user.mfa_pending_secret_enc = None
        user.mfa_pending_expires_at = None
        user.mfa_pending_attempts = 0
        user.mfa_last_counter = -1

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.mfa_reset",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        after_data={"users_reset": len(users)},
    )
    await session.commit()
    return {
        "detail": f"MFA reset for {len(users)} owner/admin account(s). They must re-register MFA."
    }


@router.post("/tenants/{tenant_id}/force-logout", response_model=dict[str, str])
async def force_logout(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> dict[str, str]:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    result = await session.execute(
        update(AuthSession)
        .where(
            AuthSession.tenant_id == tenant.id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow())
    )
    revoked = int(result.rowcount or 0)

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="admin.force_logout",
        actor_type="platform_admin",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        after_data={"revoked_sessions": revoked},
    )
    await session.commit()
    return {"detail": f"{revoked} session(s) revoked. Users must re-authenticate."}


@router.delete("/tenants/{tenant_id}", response_model=AdminTenantRead)
async def delete_tenant(
    tenant_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_platform_admin),
) -> AdminTenantRead:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")

    before = {
        "status": tenant.status.value,
        "plan_code": tenant.plan_code,
        "trial_ends_at": tenant.trial_ends_at.isoformat() if tenant.trial_ends_at else None,
    }

    tenant.status = TenantStatus.DELETED
    tenant.deleted_at = utcnow()

    await audit_service.record(
        session,
        tenant_id=tenant.id,
        action="tenant.deleted",
        actor_type="platform_admin",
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
