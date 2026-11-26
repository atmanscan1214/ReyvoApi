from __future__ import annotations

import hashlib
import html
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from reyvo.core.config import get_settings
from reyvo.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from reyvo.core.security import hash_password, verify_password
from reyvo.core.tenancy import Principal
from reyvo.core.utils import normalize_email, utcnow
from reyvo.db.enums import MemberRole, MembershipStatus, UserStatus
from reyvo.db.models import Invitation, Membership, Tenant, User
from reyvo.integrations.email.base import EmailProviderError, OutboundEmail
from reyvo.integrations.email.smtp import SmtpAdapter
from reyvo.schemas.invites import (
    InvitationAccept,
    InvitationActionRead,
    InvitationCreate,
    InvitationRead,
    PublicInvitationRead,
)
from reyvo.services import audit_service

INVITATION_TTL = timedelta(days=7)
INVITATION_SUBJECT = "You're invited to join a Reyvo workspace"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _is_expired(invitation: Invitation, now: datetime | None = None) -> bool:
    return _now_utc(invitation.expires_at) <= _now_utc(now or utcnow())


def _status(invitation: Invitation, now: datetime | None = None) -> str:
    if invitation.status == "pending" and _is_expired(invitation, now):
        return "expired"
    return invitation.status


def _invite_url(token: str) -> str:
    base = get_settings().app_public_url.rstrip("/")
    return f"{base}/invite/{token}"


async def _send_invitation_email(
    *,
    email: str,
    tenant_name: str,
    inviter_name: str,
    role: MemberRole,
    invite_url: str,
) -> str:
    safe_tenant = html.escape(tenant_name)
    safe_inviter = html.escape(inviter_name)
    safe_role = html.escape(role.value.title())
    safe_url = html.escape(invite_url, quote=True)
    message = OutboundEmail(
        to_email=email,
        subject=INVITATION_SUBJECT,
        body_text=(
            f"{inviter_name} invited you to join {tenant_name} on Reyvo "
            f"as {role.value.title()}.\n\n"
            f"Accept the invitation within seven days: {invite_url}"
        ),
        body_html=(
            f"<p>{safe_inviter} invited you to join <strong>{safe_tenant}</strong> "
            f"on Reyvo as {safe_role}.</p>"
            f'<p><a href="{safe_url}">Accept invitation</a></p>'
            "<p>This single-use link expires in seven days.</p>"
        ),
        from_name="Reyvo",
    )
    try:
        await SmtpAdapter().send_email(access_token="", email=message)
    except ServiceUnavailableError:
        return "not_configured"
    except EmailProviderError:
        return "failed"
    return "sent"


def _read_invitation(
    invitation: Invitation,
    *,
    inviter_name: str | None = None,
    now: datetime | None = None,
) -> InvitationRead:
    return InvitationRead(
        id=invitation.id,
        email=invitation.email,
        role=invitation.role,
        status=_status(invitation, now),
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        inviter_name=inviter_name,
    )


def _public_invitation(
    invitation: Invitation,
    token: str,
    *,
    account_exists: bool,
    now: datetime | None = None,
) -> PublicInvitationRead:
    return PublicInvitationRead(
        token=token,
        email=invitation.email,
        role=invitation.role,
        tenant_name=invitation.tenant.name,
        inviter_name=invitation.creator.full_name if invitation.creator else None,
        status=_status(invitation, now),
        created_at=invitation.created_at,
        expires_at=invitation.expires_at,
        accepted_at=invitation.accepted_at,
        account_exists=account_exists,
    )


def _require_usable_invitation(invitation: Invitation, now: datetime) -> None:
    if invitation.status == "accepted":
        raise BadRequestError(
            "This invitation has already been accepted.",
            code="invite_accepted",
            status_code=410,
        )
    if invitation.status == "revoked":
        raise BadRequestError(
            "This invitation has been revoked.",
            code="invite_revoked",
            status_code=410,
        )
    if _is_expired(invitation, now):
        raise BadRequestError(
            "This invitation has expired.",
            code="invite_expired",
            status_code=410,
        )


async def list_invitations(
    session: AsyncSession,
    principal: Principal,
) -> list[InvitationRead]:
    rows = (
        await session.execute(
            select(Invitation, User.full_name)
            .outerjoin(User, User.id == Invitation.created_by)
            .where(Invitation.tenant_id == principal.tenant_id)
            .order_by(Invitation.created_at.desc())
        )
    ).all()
    now = utcnow()
    return [
        _read_invitation(invitation, inviter_name=inviter_name, now=now)
        for invitation, inviter_name in rows
    ]


async def create_invitation(
    session: AsyncSession,
    principal: Principal,
    payload: InvitationCreate,
) -> InvitationActionRead:
    email = normalize_email(str(payload.email))
    if principal.role != MemberRole.OWNER and payload.role != MemberRole.MEMBER:
        raise ForbiddenError("Admins can invite members but cannot grant elevated roles.")

    await session.execute(
        select(Tenant.id).where(Tenant.id == principal.tenant_id).with_for_update()
    )
    user = await session.scalar(select(User).where(User.email == email))
    if user is not None:
        membership = await session.scalar(
            select(Membership).where(
                Membership.tenant_id == principal.tenant_id,
                Membership.user_id == user.id,
            )
        )
        if membership is not None and membership.status == MembershipStatus.ACTIVE:
            raise ConflictError("This person is already a member of the workspace.")

    now = utcnow()
    existing = await session.scalar(
        select(Invitation)
        .where(
            Invitation.tenant_id == principal.tenant_id,
            Invitation.email == email,
            Invitation.status == "pending",
        )
        .with_for_update()
    )
    if existing is not None and not _is_expired(existing, now):
        raise ConflictError("A pending invitation already exists for this email.")

    token = secrets.token_urlsafe(32)
    invitation = Invitation(
        tenant_id=principal.tenant_id,
        email=email,
        role=payload.role,
        token_hash=_token_hash(token),
        status="pending",
        created_by=principal.user_id,
        expires_at=now + INVITATION_TTL,
    )
    session.add(invitation)
    await session.flush()
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="invitation.created",
        actor_id=principal.user_id,
        entity_type="invitation",
        entity_id=invitation.id,
        after_data={
            "email": email,
            "role": payload.role.value,
            "expires_at": invitation.expires_at.isoformat(),
        },
    )
    await session.commit()
    await session.refresh(invitation)

    invite_url = _invite_url(token)
    delivery_status = await _send_invitation_email(
        email=email,
        tenant_name=principal.tenant.name,
        inviter_name=principal.user.full_name,
        role=payload.role,
        invite_url=invite_url,
    )
    result = _read_invitation(
        invitation,
        inviter_name=principal.user.full_name,
        now=now,
    )
    return InvitationActionRead(
        **result.model_dump(),
        invite_url=invite_url,
        delivery_status=delivery_status,
    )


async def resend_invitation(
    session: AsyncSession,
    principal: Principal,
    invitation_id: uuid.UUID,
) -> InvitationActionRead:
    invitation = await session.scalar(
        select(Invitation)
        .options(selectinload(Invitation.creator))
        .where(
            Invitation.id == invitation_id,
            Invitation.tenant_id == principal.tenant_id,
        )
        .with_for_update()
    )
    if invitation is None:
        raise NotFoundError("Invitation not found.")
    if invitation.status != "pending":
        raise ConflictError("Only pending or expired invitations can be resent.")
    if principal.role != MemberRole.OWNER and invitation.role != MemberRole.MEMBER:
        raise ForbiddenError("Admins can only resend member invitations.")

    now = utcnow()
    token = secrets.token_urlsafe(32)
    before = {"status": _status(invitation, now), "expires_at": invitation.expires_at.isoformat()}
    invitation.token_hash = _token_hash(token)
    invitation.expires_at = now + INVITATION_TTL
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="invitation.resent",
        actor_id=principal.user_id,
        entity_type="invitation",
        entity_id=invitation.id,
        before_data=before,
        after_data={
            "email": invitation.email,
            "status": "pending",
            "expires_at": invitation.expires_at.isoformat(),
        },
    )
    await session.commit()
    await session.refresh(invitation)

    invite_url = _invite_url(token)
    delivery_status = await _send_invitation_email(
        email=invitation.email,
        tenant_name=invitation.tenant.name,
        inviter_name=invitation.creator.full_name if invitation.creator else "A workspace owner",
        role=invitation.role,
        invite_url=invite_url,
    )
    result = _read_invitation(
        invitation,
        inviter_name=invitation.creator.full_name if invitation.creator else None,
        now=now,
    )
    return InvitationActionRead(
        **result.model_dump(),
        invite_url=invite_url,
        delivery_status=delivery_status,
    )


async def revoke_invitation(
    session: AsyncSession,
    principal: Principal,
    invitation_id: uuid.UUID,
) -> InvitationRead:
    invitation = await session.scalar(
        select(Invitation)
        .options(selectinload(Invitation.creator))
        .where(
            Invitation.id == invitation_id,
            Invitation.tenant_id == principal.tenant_id,
        )
        .with_for_update()
    )
    if invitation is None:
        raise NotFoundError("Invitation not found.")
    if invitation.status == "accepted":
        raise ConflictError("An accepted invitation cannot be revoked.")
    if principal.role != MemberRole.OWNER and invitation.role != MemberRole.MEMBER:
        raise ForbiddenError("Admins can only revoke member invitations.")
    if invitation.status != "revoked":
        now = utcnow()
        before = {"status": _status(invitation, now)}
        invitation.status = "revoked"
        invitation.revoked_at = now
        await audit_service.record(
            session,
            tenant_id=principal.tenant_id,
            action="invitation.revoked",
            actor_id=principal.user_id,
            entity_type="invitation",
            entity_id=invitation.id,
            before_data=before,
            after_data={"email": invitation.email, "status": "revoked"},
        )
        await session.commit()
        await session.refresh(invitation)

    return _read_invitation(
        invitation,
        inviter_name=invitation.creator.full_name if invitation.creator else None,
    )


async def get_public_invitation(
    session: AsyncSession,
    token: str,
) -> PublicInvitationRead:
    invitation = await session.scalar(
        select(Invitation)
        .options(selectinload(Invitation.tenant), selectinload(Invitation.creator))
        .where(Invitation.token_hash == _token_hash(token))
    )
    if invitation is None:
        raise NotFoundError("This invitation link is invalid.")

    now = utcnow()
    if invitation.status == "revoked":
        raise BadRequestError(
            "This invitation has been revoked.",
            code="invite_revoked",
            status_code=410,
        )
    user = await session.scalar(select(User.id).where(User.email == invitation.email))
    return _public_invitation(invitation, token, account_exists=user is not None, now=now)


async def accept_invitation(
    session: AsyncSession,
    token: str,
    payload: InvitationAccept,
) -> PublicInvitationRead:
    invitation = await session.scalar(
        select(Invitation)
        .options(selectinload(Invitation.tenant), selectinload(Invitation.creator))
        .where(Invitation.token_hash == _token_hash(token))
        .with_for_update()
    )
    if invitation is None:
        raise NotFoundError("This invitation link is invalid.")

    now = utcnow()
    _require_usable_invitation(invitation, now)
    user = await session.scalar(
        select(User).where(User.email == invitation.email).with_for_update()
    )
    if user is None:
        full_name = (payload.full_name or "").strip()
        if not full_name:
            raise BadRequestError("Enter your full name to accept this invitation.")
        user = User(
            email=invitation.email,
            password_hash=hash_password(payload.password),
            full_name=full_name,
            email_verified_at=now,
            status=UserStatus.ACTIVE,
        )
        session.add(user)
        await session.flush()
        account_exists = False
    else:
        if user.status == UserStatus.DISABLED:
            raise ForbiddenError("This user account is disabled.")
        if not verify_password(payload.password, user.password_hash):
            raise UnauthorizedError("Enter the current password for this Reyvo account.")
        account_exists = True

    membership = await session.scalar(
        select(Membership)
        .where(
            Membership.tenant_id == invitation.tenant_id,
            Membership.user_id == user.id,
        )
        .with_for_update()
    )
    if membership is not None and membership.status == MembershipStatus.ACTIVE:
        raise ConflictError("This account is already a member of the workspace.")

    if membership is None:
        membership = Membership(
            tenant_id=invitation.tenant_id,
            user_id=user.id,
            role=invitation.role,
            status=MembershipStatus.ACTIVE,
        )
        session.add(membership)
        await session.flush()
        membership_action = "membership.created"
        membership_before = None
    else:
        membership_action = "membership.reactivated"
        membership_before = {"role": membership.role.value, "status": membership.status.value}
        membership.role = invitation.role
        membership.status = MembershipStatus.ACTIVE

    invitation.status = "accepted"
    invitation.accepted_at = now
    invitation.accepted_user_id = user.id
    await audit_service.record(
        session,
        tenant_id=invitation.tenant_id,
        action=membership_action,
        actor_id=user.id,
        entity_type="membership",
        entity_id=membership.id,
        before_data=membership_before,
        after_data={"email": invitation.email, "role": invitation.role.value, "status": "active"},
    )
    await audit_service.record(
        session,
        tenant_id=invitation.tenant_id,
        action="invitation.accepted",
        actor_id=user.id,
        entity_type="invitation",
        entity_id=invitation.id,
        before_data={"status": "pending"},
        after_data={"status": "accepted", "email": invitation.email},
    )
    await session.commit()
    await session.refresh(invitation)
    return _public_invitation(invitation, token, account_exists=account_exists, now=now)
