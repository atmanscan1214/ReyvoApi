from __future__ import annotations

import html
import secrets
import uuid
from datetime import timedelta
from typing import cast

from sqlalchemy import select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from reyvo.core.config import get_settings
from reyvo.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    ServiceUnavailableError,
    UnauthorizedError,
)
from reyvo.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    verify_password,
)
from reyvo.core.tenancy import Principal
from reyvo.core.utils import normalize_email, unique_slug, utcnow
from reyvo.db.enums import (
    MemberRole,
    MembershipStatus,
    SubscriptionStatus,
    TenantStatus,
    UserStatus,
)
from reyvo.db.models import AuthSession, Membership, Subscription, Tenant, User
from reyvo.integrations.email.base import EmailProviderError, OutboundEmail
from reyvo.integrations.email.smtp import SmtpAdapter
from reyvo.schemas.auth import (
    EmailChangeRead,
    EmailChangeRequest,
    LoginRequest,
    ProfileUpdate,
    RegisterRequest,
    TenantSummary,
    TokenPair,
)
from reyvo.services import audit_service

EMAIL_CHANGE_TTL = timedelta(hours=24)
PASSWORD_RESET_TTL = timedelta(minutes=30)
VERIFICATION_TTL = timedelta(hours=24)


def _ensure_tenant_usable(tenant: Tenant) -> None:
    if tenant.status in {TenantStatus.SUSPENDED, TenantStatus.DELETED, TenantStatus.CANCELED}:
        raise ForbiddenError("This workspace is not available. Contact your administrator.")


def _ensure_user_active(user: User) -> None:
    # ACTIVE and VERIFIED both mean the account may sign in. DISABLED is the only
    # state that blocks access; verification is tracked separately so it never
    # locks a user out after they confirm their address.
    if user.status == UserStatus.DISABLED:
        raise ForbiddenError("This user account is disabled.")


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _is_expired(value) -> bool:
    if value is None:
        return True
    now = utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=now.tzinfo)
    return value <= now


def _app_url(path: str) -> str:
    return f"{get_settings().app_public_url.rstrip('/')}{path}"


async def _send_account_email(
    *, to_email: str, subject: str, body_text: str, body_html: str
) -> str:
    """Best-effort transactional email. Returns sent / failed / not_configured."""
    message = OutboundEmail(
        to_email=to_email,
        subject=subject,
        body_text=body_text,
        body_html=body_html,
        from_name="Reyvo",
    )
    try:
        await SmtpAdapter().send_email(access_token="", email=message)
    except ServiceUnavailableError:
        return "not_configured"
    except EmailProviderError:
        return "failed"
    return "sent"


async def _revoke_user_sessions(
    session: AsyncSession, user_id: uuid.UUID, *, keep_session_id: uuid.UUID | None = None
) -> int:
    stmt = update(AuthSession).where(
        AuthSession.user_id == user_id,
        AuthSession.revoked_at.is_(None),
    )
    if keep_session_id is not None:
        stmt = stmt.where(AuthSession.id != keep_session_id)
    result = cast(CursorResult, await session.execute(stmt.values(revoked_at=utcnow())))
    return int(result.rowcount or 0)


async def _tenant_id_for_user(session: AsyncSession, user_id: uuid.UUID) -> uuid.UUID | None:
    """Return the user's first active workspace so account events land in its audit log."""
    return await session.scalar(
        select(Membership.tenant_id)
        .where(
            Membership.user_id == user_id,
            Membership.status == MembershipStatus.ACTIVE,
        )
        .order_by(Membership.created_at)
        .limit(1)
    )



async def build_token_pair(
    session: AsyncSession,
    principal: Principal,
    *,
    metadata: dict[str, str | None] | None = None,
    auth_session_id: uuid.UUID | None = None,
) -> TokenPair:
    settings = get_settings()
    now = utcnow()
    if auth_session_id is None:
        auth_session = AuthSession(
            user_id=principal.user_id,
            tenant_id=principal.tenant_id,
            user_agent=(metadata or {}).get("user_agent"),
            ip_address=(metadata or {}).get("ip_address"),
            last_used_at=now,
            expires_at=now + timedelta(days=settings.refresh_token_expire_days),
        )
        session.add(auth_session)
        principal.user.last_login_at = now
        await audit_service.record(
            session,
            tenant_id=principal.tenant_id,
            action="auth.login",
            actor_id=principal.user_id,
            entity_type="user",
            entity_id=principal.user_id,
            ip_address=(metadata or {}).get("ip_address"),
            user_agent=(metadata or {}).get("user_agent"),
            request_id=(metadata or {}).get("request_id"),
        )
        await session.commit()
        await session.refresh(auth_session)
        auth_session_id = auth_session.id

    access_token = create_access_token(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        role=principal.role,
        session_id=auth_session_id,
    )
    refresh_token = create_refresh_token(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        session_id=auth_session_id,
    )
    return TokenPair(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.access_token_expire_minutes * 60,
        tenant=TenantSummary(
            id=principal.tenant.id,
            name=principal.tenant.name,
            slug=principal.tenant.slug,
        ),
    )


async def register(session: AsyncSession, payload: RegisterRequest) -> Principal:
    email = normalize_email(payload.email)
    existing = await session.scalar(select(User).where(User.email == email))
    if existing is not None:
        raise ConflictError("An account with this email already exists.")

    user = User(
        email=email,
        password_hash=hash_password(payload.password),
        full_name=payload.full_name.strip(),
        status=UserStatus.ACTIVE,
    )
    session.add(user)
    await session.flush()

    tenant = Tenant(
        name=payload.agency_name.strip(),
        slug=unique_slug(payload.agency_name),
        status=TenantStatus.TRIAL,
        plan_code="trial",
        timezone=payload.timezone,
        physical_address=payload.physical_address,
    )
    session.add(tenant)
    await session.flush()

    membership = Membership(
        tenant_id=tenant.id,
        user_id=user.id,
        role=MemberRole.OWNER,
        status=MembershipStatus.ACTIVE,
    )
    session.add(membership)

    trial_end = utcnow() + timedelta(days=14)
    tenant.trial_ends_at = trial_end
    session.add(
        Subscription(
            tenant_id=tenant.id,
            plan_code="trial",
            status=SubscriptionStatus.TRIALING,
            trial_ends_at=trial_end,
        )
    )
    await session.commit()
    await session.refresh(user)
    await session.refresh(tenant)
    await session.refresh(membership)
    await send_verification_email(session, user)
    return Principal(user=user, tenant=tenant, membership=membership)


async def authenticate(session: AsyncSession, payload: LoginRequest) -> Principal:
    email = normalize_email(payload.email)
    user = await session.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(payload.password, user.password_hash):
        raise UnauthorizedError("Invalid email or password.")
    _ensure_user_active(user)

    stmt = (
        select(Membership)
        .options(selectinload(Membership.user), selectinload(Membership.tenant))
        .join(Tenant, Tenant.id == Membership.tenant_id)
        .where(
            Membership.user_id == user.id,
            Membership.status == MembershipStatus.ACTIVE,
        )
    )
    if payload.tenant_slug:
        stmt = stmt.where(Tenant.slug == payload.tenant_slug.strip().lower())
    memberships = list((await session.scalars(stmt)).all())

    if not memberships:
        raise ForbiddenError("No active workspace membership was found for this account.")
    if len(memberships) > 1 and not payload.tenant_slug:
        raise BadRequestError(
            "This account belongs to multiple workspaces. Provide tenant_slug to sign in."
        )

    membership = memberships[0]
    tenant = membership.tenant
    # Platform staff must be able to sign in to a suspended workspace so they can
    # investigate and reactivate it. Tenant members remain blocked.
    if not user.is_platform_admin:
        _ensure_tenant_usable(tenant)

    await session.commit()
    return Principal(user=user, tenant=tenant, membership=membership)


async def principal_from_access_token(session: AsyncSession, token: str) -> Principal:
    claims = decode_token(token, expected_type="access")
    try:
        user_id = uuid.UUID(str(claims["sub"]))
        tenant_id = uuid.UUID(str(claims["tid"]))
        session_id = uuid.UUID(str(claims["sid"]))
    except (KeyError, ValueError) as exc:
        raise UnauthorizedError("The access token is malformed.") from exc

    auth_session = await session.scalar(
        select(AuthSession).where(
            AuthSession.id == session_id,
            AuthSession.user_id == user_id,
            AuthSession.tenant_id == tenant_id,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > utcnow(),
        )
    )
    if auth_session is None:
        raise UnauthorizedError("This sign-in has ended. Please sign in again.")

    stmt = (
        select(Membership)
        .options(selectinload(Membership.user), selectinload(Membership.tenant))
        .where(Membership.user_id == user_id, Membership.tenant_id == tenant_id)
    )
    membership = await session.scalar(stmt)
    if membership is None or membership.status != MembershipStatus.ACTIVE:
        raise ForbiddenError("Your workspace membership is no longer active.")

    _ensure_user_active(membership.user)
    # Platform admins can access suspended tenants via access token to investigate/reactivate.
    if not membership.user.is_platform_admin:
        _ensure_tenant_usable(membership.tenant)
    return Principal(
        user=membership.user,
        tenant=membership.tenant,
        membership=membership,
        auth_session_id=auth_session.id,
    )


async def refresh(
    session: AsyncSession, *, refresh_token: str, tenant_id: uuid.UUID | None = None
) -> Principal:
    claims = decode_token(refresh_token, expected_type="refresh")
    try:
        user_id = uuid.UUID(str(claims["sub"]))
        token_tenant_id = uuid.UUID(str(claims["tid"]))
        session_id = uuid.UUID(str(claims["sid"]))
    except (KeyError, ValueError) as exc:
        raise UnauthorizedError("The refresh token is malformed.") from exc

    if tenant_id is not None and tenant_id != token_tenant_id:
        raise UnauthorizedError("The refresh token does not belong to this workspace.")

    auth_session = await session.scalar(
        select(AuthSession).where(
            AuthSession.id == session_id,
            AuthSession.user_id == user_id,
            AuthSession.tenant_id == token_tenant_id,
            AuthSession.revoked_at.is_(None),
            AuthSession.expires_at > utcnow(),
        )
    )
    if auth_session is None:
        raise UnauthorizedError("This sign-in has ended. Please sign in again.")

    stmt = (
        select(Membership)
        .options(selectinload(Membership.user), selectinload(Membership.tenant))
        .where(
            Membership.user_id == user_id,
            Membership.tenant_id == token_tenant_id,
        )
    )
    membership = await session.scalar(stmt)
    if membership is None or membership.status != MembershipStatus.ACTIVE:
        raise ForbiddenError("Your workspace membership is no longer active.")

    _ensure_user_active(membership.user)
    # Platform admins can refresh tokens for suspended tenants to investigate/reactivate.
    if not membership.user.is_platform_admin:
        _ensure_tenant_usable(membership.tenant)
    auth_session.last_used_at = utcnow()
    await session.commit()
    return Principal(
        user=membership.user,
        tenant=membership.tenant,
        membership=membership,
        auth_session_id=auth_session.id,
    )


# ---------------------------------------------------------------------------
# Account lifecycle: profile, email change, verification, password reset
# ---------------------------------------------------------------------------


async def update_profile(
    session: AsyncSession, principal: Principal, payload: ProfileUpdate
) -> User:
    user = principal.user
    data = payload.model_dump(exclude_unset=True)

    if "full_name" in data:
        name = (data["full_name"] or "").strip()
        if not name:
            raise BadRequestError("Enter your full name.")
        user.full_name = name

    session.add(user)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="user.profile_updated",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=user.id,
        after_data={key: data[key] for key in ("full_name",) if key in data},
    )
    await session.commit()
    await session.refresh(user)
    return user


async def request_email_change(
    session: AsyncSession, principal: Principal, payload: EmailChangeRequest
) -> EmailChangeRead:
    user = principal.user
    new_email = normalize_email(payload.email)

    if new_email == user.email:
        raise BadRequestError(
            "That is already your email address.", code="email_unchanged"
        )
    if not verify_password(payload.current_password, user.password_hash):
        raise UnauthorizedError(
            "That password isn’t right. Try again.", code="current_password_invalid"
        )

    existing = await session.scalar(select(User).where(User.email == new_email))
    if existing is not None and existing.id != user.id:
        raise ConflictError("That email address is already in use.", code="email_taken")

    token = _new_token()
    expires_at = utcnow() + EMAIL_CHANGE_TTL
    user.pending_email = new_email
    user.email_change_token = token
    user.email_change_expires_at = expires_at
    session.add(user)

    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="user.email_change_requested",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=user.id,
        after_data={"pending_email": new_email, "expires_at": expires_at.isoformat()},
    )
    await session.commit()

    safe_email = html.escape(new_email)
    confirm_url = _app_url(f"/confirm-email-change?token={token}")
    await _send_account_email(
        to_email=new_email,
        subject="Confirm your new Reyvo email address",
        body_text=(
            f"Confirm {new_email} as the sign-in address for your Reyvo account.\n\n"
            f"Open this single-use link within 24 hours: {confirm_url}\n\n"
            "Confirming signs out every other session."
        ),
        body_html=(
            f"<p>Confirm <strong>{safe_email}</strong> as the sign-in address for your "
            "Reyvo account.</p>"
            f'<p><a href="{html.escape(confirm_url, quote=True)}">Confirm email address</a></p>'
            "<p>This single-use link expires in 24 hours. Confirming signs out every other "
            "session.</p>"
        ),
    )
    return EmailChangeRead(pending_email=new_email, expires_at=expires_at)


async def cancel_email_change(session: AsyncSession, principal: Principal) -> None:
    """Discard a pending email change so the current address stays in place."""
    user = principal.user
    if not user.pending_email and not user.email_change_token:
        return

    user.pending_email = None
    user.email_change_token = None
    user.email_change_expires_at = None
    session.add(user)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="user.email_change_cancelled",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=user.id,
    )
    await session.commit()


async def confirm_email_change(session: AsyncSession, token: str) -> User:
    user = await session.scalar(select(User).where(User.email_change_token == token))
    if user is None:
        raise BadRequestError(
            "This email-change link is invalid or has already been used.",
            code="email_change_invalid",
        )
    if _is_expired(user.email_change_expires_at) or not user.pending_email:
        raise BadRequestError(
            "This email-change link has expired. Start the change again.",
            code="email_change_expired",
        )

    new_email = normalize_email(user.pending_email)
    existing = await session.scalar(select(User).where(User.email == new_email))
    if existing is not None and existing.id != user.id:
        raise ConflictError("That email address is already in use.", code="email_taken")

    previous_email = user.email
    now = utcnow()
    user.email = new_email
    user.pending_email = None
    user.email_change_token = None
    user.email_change_expires_at = None
    user.email_verified_at = now
    user.verified_at = now
    user.verification_token = None
    user.verification_expires_at = None
    if user.status == UserStatus.ACTIVE:
        user.status = UserStatus.VERIFIED
    session.add(user)

    revoked = await _revoke_user_sessions(session, user.id)
    await audit_service.record(
        session,
        tenant_id=await _tenant_id_for_user(session, user.id),
        action="user.email_changed",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        before_data={"email": previous_email},
        after_data={"email": new_email, "revoked_sessions": revoked},
    )
    await session.commit()
    await session.refresh(user)
    return user


async def send_verification_email(session: AsyncSession, user: User) -> str:
    """Issue (or reissue) a 24-hour verification token and email the link."""
    if user.email_verified_at is not None:
        return "already_verified"

    token = _new_token()
    expires_at = utcnow() + VERIFICATION_TTL
    user.verification_token = token
    user.verification_expires_at = expires_at
    session.add(user)
    await session.commit()

    safe_email = html.escape(user.email)
    verify_url = _app_url(f"/verify-email?token={token}")
    return await _send_account_email(
        to_email=user.email,
        subject="Verify your Reyvo email address",
        body_text=(
            f"Verify {user.email} to finish setting up your Reyvo account.\n\n"
            f"Open this single-use link within 24 hours: {verify_url}"
        ),
        body_html=(
            f"<p>Verify <strong>{safe_email}</strong> to finish setting up your Reyvo "
            "account.</p>"
            f'<p><a href="{html.escape(verify_url, quote=True)}">Verify email address</a></p>'
            "<p>This single-use link expires in 24 hours.</p>"
        ),
    )


async def resend_verification(session: AsyncSession, email: str) -> None:
    """Resend a verification link without revealing whether the account exists."""
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None or user.status == UserStatus.DISABLED:
        return
    await send_verification_email(session, user)


async def verify_email(session: AsyncSession, token: str) -> User:
    user = await session.scalar(select(User).where(User.verification_token == token))
    if user is None:
        raise BadRequestError(
            "This verification link is invalid or has already been used.",
            code="verification_invalid",
        )
    if _is_expired(user.verification_expires_at):
        raise BadRequestError(
            "This verification link has expired. Request a new one.",
            code="verification_expired",
        )

    now = utcnow()
    user.email_verified_at = now
    user.verified_at = now
    user.status = UserStatus.VERIFIED
    user.verification_token = None
    user.verification_expires_at = None
    session.add(user)
    await audit_service.record(
        session,
        tenant_id=await _tenant_id_for_user(session, user.id),
        action="user.email_verified",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
    )
    await session.commit()
    await session.refresh(user)
    return user


async def request_password_reset(session: AsyncSession, email: str) -> None:
    """Issue a 30-minute reset link. Never reveals whether the address exists."""
    user = await session.scalar(select(User).where(User.email == normalize_email(email)))
    if user is None or user.status == UserStatus.DISABLED:
        return

    token = _new_token()
    expires_at = utcnow() + PASSWORD_RESET_TTL
    user.password_reset_token = token
    user.password_reset_expires_at = expires_at
    session.add(user)
    await audit_service.record(
        session,
        tenant_id=await _tenant_id_for_user(session, user.id),
        action="user.password_reset_requested",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
    )
    await session.commit()

    reset_url = _app_url(f"/reset-password?token={token}")
    await _send_account_email(
        to_email=user.email,
        subject="Reset your Reyvo password",
        body_text=(
            "We received a request to reset your Reyvo password.\n\n"
            f"Open this single-use link within 30 minutes: {reset_url}\n\n"
            "If you did not request this, you can ignore this email."
        ),
        body_html=(
            "<p>We received a request to reset your Reyvo password.</p>"
            f'<p><a href="{html.escape(reset_url, quote=True)}">Reset password</a></p>'
            "<p>This single-use link expires in 30 minutes. If you did not request this, "
            "you can ignore this email.</p>"
        ),
    )


async def reset_password(session: AsyncSession, *, token: str, password: str) -> User:
    user = await session.scalar(select(User).where(User.password_reset_token == token))
    if user is None:
        raise BadRequestError(
            "This reset link is invalid or has already been used.", code="reset_invalid"
        )
    if _is_expired(user.password_reset_expires_at):
        raise BadRequestError(
            "This reset link has expired. Request a new one.", code="reset_expired"
        )

    user.password_hash = hash_password(password)
    user.password_reset_token = None
    user.password_reset_expires_at = None
    session.add(user)
    revoked = await _revoke_user_sessions(session, user.id)
    await audit_service.record(
        session,
        tenant_id=await _tenant_id_for_user(session, user.id),
        action="user.password_reset",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        after_data={"revoked_sessions": revoked},
    )
    await session.commit()
    await session.refresh(user)
    return user
