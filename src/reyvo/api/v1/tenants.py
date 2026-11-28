from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import get_pagination, get_principal, require_roles
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.db.enums import MemberRole
from reyvo.db.session import get_db
from reyvo.schemas.admin import SupportAccessRead
from reyvo.schemas.common import Page
from reyvo.schemas.invites import (
    InvitationActionRead,
    InvitationCreate,
    InvitationRead,
)
from reyvo.schemas.sso import SSOSettingsUpdate, SSOStatus
from reyvo.schemas.tenant import (
    AuditLogRead,
    MemberRead,
    MemberUpdate,
    SendingPauseRequest,
    TenantRead,
    TenantUpdate,
    UsageRead,
)
from reyvo.services import invitation_service, sso_service, tenant_service

router = APIRouter(prefix="/tenants", tags=["tenants"])


@router.get("/current", response_model=TenantRead)
async def get_current_tenant(principal: Principal = Depends(get_principal)) -> TenantRead:
    return TenantRead.model_validate(principal.tenant)


@router.patch("/current", response_model=TenantRead)
async def update_current_tenant(
    payload: TenantUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> TenantRead:
    tenant = await tenant_service.update_tenant(session, principal, payload)
    return TenantRead.model_validate(tenant)


@router.post("/current/sending-pause", response_model=TenantRead)
async def set_current_sending_pause(
    payload: SendingPauseRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> TenantRead:
    tenant = await tenant_service.set_sending_pause(session, principal, payload)
    return TenantRead.model_validate(tenant)


@router.get("/current/members", response_model=list[MemberRead])
async def list_members(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> list[MemberRead]:
    return await tenant_service.list_members(session, principal.tenant_id)


@router.patch("/current/members/{membership_id}", response_model=MemberRead)
async def update_member(
    membership_id: uuid.UUID,
    payload: MemberUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER)),
) -> MemberRead:
    return await tenant_service.update_member_role(session, principal, membership_id, payload.role)


@router.delete("/current/members/{membership_id}", response_model=MemberRead)
async def remove_member(
    membership_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER)),
) -> MemberRead:
    return await tenant_service.remove_member(session, principal, membership_id)


@router.get("/current/invitations", response_model=list[InvitationRead])
async def list_invitations(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> list[InvitationRead]:
    return await invitation_service.list_invitations(session, principal)


@router.post(
    "/current/invitations",
    response_model=InvitationActionRead,
    status_code=201,
)
async def create_invitation(
    payload: InvitationCreate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> InvitationActionRead:
    return await invitation_service.create_invitation(session, principal, payload)


@router.post(
    "/current/invitations/{invitation_id}/resend",
    response_model=InvitationActionRead,
)
async def resend_invitation(
    invitation_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> InvitationActionRead:
    return await invitation_service.resend_invitation(session, principal, invitation_id)


@router.delete(
    "/current/invitations/{invitation_id}",
    response_model=InvitationRead,
)
async def revoke_invitation(
    invitation_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> InvitationRead:
    return await invitation_service.revoke_invitation(session, principal, invitation_id)


@router.get("/current/usage", response_model=UsageRead)
async def get_usage(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> UsageRead:
    return await tenant_service.usage(session, principal)


@router.get("/current/audit-logs", response_model=Page[AuditLogRead])
async def list_audit_logs(
    action: str | None = Query(default=None),
    actor_type: str | None = Query(default=None, max_length=40),
    search: str | None = Query(default=None, max_length=255),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    pagination: Pagination = Depends(get_pagination),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> Page[AuditLogRead]:
    entries, total = await tenant_service.list_audit_logs(
        session,
        principal,
        pagination,
        action=action,
        actor_type=actor_type,
        search=search,
        since=since,
        until=until,
    )
    return Page[AuditLogRead](
        items=[AuditLogRead.model_validate(entry) for entry in entries],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.get("/current/audit-logs/export")
async def export_audit_logs(
    action: str | None = Query(default=None),
    actor_type: str | None = Query(default=None, max_length=40),
    search: str | None = Query(default=None, max_length=255),
    since: datetime | None = Query(default=None),
    until: datetime | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> Response:
    entries = await tenant_service.export_audit_logs(
        session,
        principal,
        action=action,
        actor_type=actor_type,
        search=search,
        since=since,
        until=until,
    )
    return Response(
        content=f"\ufeff{tenant_service.audit_logs_csv(entries)}",
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="tenant-audit.csv"'},
    )


@router.get("/current/sso", response_model=SSOStatus)
async def get_sso_status(
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> SSOStatus:
    return sso_service.status_for_tenant(principal.tenant)


@router.patch("/current/sso", response_model=SSOStatus)
async def update_sso_settings(
    payload: SSOSettingsUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> SSOStatus:
    return await sso_service.update_settings(session, principal, payload)


@router.delete("/current/sso", response_model=SSOStatus)
async def delete_sso_settings(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER, MemberRole.ADMIN)),
) -> SSOStatus:
    return await sso_service.delete_settings(session, principal)


@router.delete("/current", response_model=TenantRead)
async def delete_current_tenant(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER)),
) -> TenantRead:
    tenant = await tenant_service.delete_workspace(session, principal)
    return TenantRead.model_validate(tenant)


@router.get("/current/export", response_model=dict[str, str])
async def export_current_tenant(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(require_roles(MemberRole.OWNER)),
) -> dict[str, str]:
    export = await tenant_service.export_workspace(session, principal)
    return export


@router.get("/current/support-access", response_model=list[SupportAccessRead])
async def list_current_support_access(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> list[SupportAccessRead]:
    """Active platform support access for this workspace, visible to every member."""
    grants = await tenant_service.active_support_access(session, principal.tenant_id)
    return [SupportAccessRead.model_validate(grant) for grant in grants]
