from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.config import get_settings
from reyvo.core.exceptions import BadRequestError, ConflictError, NotFoundError, UnauthorizedError
from reyvo.core.security import decrypt_secret, encrypt_secret, hash_password, verify_password
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import MembershipStatus
from reyvo.db.models import AuthSession, Membership, MfaChallenge, Tenant, User
from reyvo.schemas.auth import TokenPair
from reyvo.schemas.security import MfaEnrollmentRead, MfaLoginChallenge, MfaStatusRead, SessionRead
from reyvo.services import audit_service, auth_service

MFA_STEP_SECONDS = 30
MFA_WINDOW = 1
MFA_MAX_ATTEMPTS = 5
MFA_ENROLLMENT_TTL = timedelta(minutes=10)
MFA_CHALLENGE_TTL = timedelta(minutes=5)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _totp_counter(secret: str, code: str, *, last_counter: int = -1) -> int | None:
    if len(code) != 6 or not code.isdigit():
        return None

    try:
        key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    except (ValueError, base64.binascii.Error):
        return None

    now_counter = int(utcnow().timestamp()) // MFA_STEP_SECONDS
    for counter in range(now_counter - MFA_WINDOW, now_counter + MFA_WINDOW + 1):
        if counter <= last_counter or counter < 0:
            continue
        digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
        candidate = f"{value % 1_000_000:06d}"
        if hmac.compare_digest(candidate, code):
            return counter
    return None


def _new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_uri(secret: str, email: str) -> str:
    issuer = "Reyvo"
    label = quote(f"{issuer}:{email}")
    query = urlencode(
        {
            "secret": secret,
            "issuer": issuer,
            "algorithm": "SHA1",
            "digits": "6",
            "period": str(MFA_STEP_SECONDS),
        }
    )
    return f"otpauth://totp/{label}?{query}"


def _meta(metadata: dict[str, str | None] | None) -> dict[str, str | None]:
    return metadata or {}


def mfa_status(principal: Principal) -> MfaStatusRead:
    user = principal.user
    pending = bool(
        user.mfa_pending_secret_enc
        and user.mfa_pending_expires_at
        and _as_utc(user.mfa_pending_expires_at) > utcnow()
    )
    return MfaStatusRead(
        enabled=bool(user.mfa_secret_enc),
        enabled_at=user.mfa_enabled_at,
        pending=pending,
        pending_expires_at=user.mfa_pending_expires_at if pending else None,
    )


async def begin_mfa_enrollment(session: AsyncSession, principal: Principal) -> MfaEnrollmentRead:
    user = await session.scalar(select(User).where(User.id == principal.user_id).with_for_update())
    if user is None:
        raise UnauthorizedError("Your account is no longer available.")

    secret = _new_secret()
    now = utcnow()
    user.mfa_pending_secret_enc = encrypt_secret(secret)
    user.mfa_pending_expires_at = now + MFA_ENROLLMENT_TTL
    user.mfa_pending_attempts = 0
    await session.commit()
    return MfaEnrollmentRead(
        secret=secret,
        otpauth_uri=_totp_uri(secret, user.email),
        expires_at=user.mfa_pending_expires_at,
    )


async def cancel_mfa_enrollment(session: AsyncSession, principal: Principal) -> None:
    user = await session.scalar(select(User).where(User.id == principal.user_id).with_for_update())
    if user is None:
        raise UnauthorizedError("Your account is no longer available.")
    user.mfa_pending_secret_enc = None
    user.mfa_pending_expires_at = None
    user.mfa_pending_attempts = 0
    await session.commit()


async def confirm_mfa_enrollment(
    session: AsyncSession,
    principal: Principal,
    *,
    code: str,
    metadata: dict[str, str | None] | None = None,
) -> MfaStatusRead:
    user = await session.scalar(select(User).where(User.id == principal.user_id).with_for_update())
    if user is None:
        raise UnauthorizedError("Your account is no longer available.")
    now = utcnow()
    if (
        not user.mfa_pending_secret_enc
        or not user.mfa_pending_expires_at
        or _as_utc(user.mfa_pending_expires_at) <= now
    ):
        user.mfa_pending_secret_enc = None
        user.mfa_pending_expires_at = None
        user.mfa_pending_attempts = 0
        await session.commit()
        raise ConflictError("MFA setup expired. Start again to receive a new setup key.")

    secret = decrypt_secret(user.mfa_pending_secret_enc)
    counter = _totp_counter(secret, code, last_counter=-1)
    if counter is None:
        user.mfa_pending_attempts += 1
        attempts_left = max(0, MFA_MAX_ATTEMPTS - user.mfa_pending_attempts)
        if user.mfa_pending_attempts >= MFA_MAX_ATTEMPTS:
            user.mfa_pending_secret_enc = None
            user.mfa_pending_expires_at = None
            user.mfa_pending_attempts = 0
        await session.commit()
        raise UnauthorizedError(
            "That authentication code is not valid.",
            code="mfa_code_invalid",
            details={"attempts_left": attempts_left},
        )

    user.mfa_secret_enc = user.mfa_pending_secret_enc
    user.mfa_enabled_at = now
    user.mfa_last_counter = counter
    user.mfa_pending_secret_enc = None
    user.mfa_pending_expires_at = None
    user.mfa_pending_attempts = 0
    meta = _meta(metadata)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="security.mfa_enabled",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=principal.user_id,
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    return mfa_status(principal)


async def disable_mfa(
    session: AsyncSession,
    principal: Principal,
    *,
    code: str,
    metadata: dict[str, str | None] | None = None,
) -> MfaStatusRead:
    user = await session.scalar(select(User).where(User.id == principal.user_id).with_for_update())
    if user is None or not user.mfa_secret_enc:
        raise ConflictError("Two-factor authentication is not enabled.")
    if user.is_platform_admin:
        raise BadRequestError(
            "Platform administrators must keep two-factor authentication enabled."
        )

    secret = decrypt_secret(user.mfa_secret_enc)
    counter = _totp_counter(secret, code, last_counter=user.mfa_last_counter)
    if counter is None:
        raise UnauthorizedError("That authentication code is not valid.", code="mfa_code_invalid")

    user.mfa_secret_enc = None
    user.mfa_enabled_at = None
    user.mfa_pending_secret_enc = None
    user.mfa_pending_expires_at = None
    user.mfa_pending_attempts = 0
    user.mfa_last_counter = -1
    now = utcnow()
    other_sessions = list(
        (
            await session.scalars(
                select(AuthSession)
                .where(
                    AuthSession.user_id == principal.user_id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.id != principal.auth_session_id,
                )
                .with_for_update()
            )
        ).all()
    )
    for auth_session in other_sessions:
        auth_session.revoked_at = now

    meta = _meta(metadata)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="security.mfa_disabled",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=principal.user_id,
        before_data={"enabled": True},
        after_data={"enabled": False, "revoked_sessions": len(other_sessions)},
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    return mfa_status(principal)


async def create_login_challenge(
    session: AsyncSession,
    principal: Principal,
    *,
    setup_required: bool = False,
    metadata: dict[str, str | None] | None = None,
) -> MfaLoginChallenge:
    token = secrets.token_urlsafe(32)
    expires_at = utcnow() + (MFA_ENROLLMENT_TTL if setup_required else MFA_CHALLENGE_TTL)
    challenge = MfaChallenge(
        user_id=principal.user_id,
        tenant_id=principal.tenant_id,
        token_hash=hashlib.sha256(token.encode()).hexdigest(),
        purpose="setup" if setup_required else "login",
        expires_at=expires_at,
    )
    session.add(challenge)
    meta = _meta(metadata)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="auth.mfa_setup_required" if setup_required else "auth.mfa_challenge_issued",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=principal.user_id,
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    return MfaLoginChallenge(
        challenge_id=token,
        expires_at=expires_at,
        setup_required=setup_required,
    )


async def begin_required_mfa_setup(
    session: AsyncSession,
    *,
    challenge_id: str,
) -> MfaEnrollmentRead:
    challenge = await session.scalar(
        select(MfaChallenge)
        .where(
            MfaChallenge.token_hash == hashlib.sha256(challenge_id.encode()).hexdigest(),
            MfaChallenge.purpose == "setup",
            MfaChallenge.used_at.is_(None),
        )
        .with_for_update()
    )
    if challenge is None or _as_utc(challenge.expires_at) <= utcnow():
        raise UnauthorizedError("This MFA setup challenge is invalid or expired.")

    user = await session.scalar(select(User).where(User.id == challenge.user_id).with_for_update())
    if user is None or not user.is_platform_admin or user.mfa_secret_enc:
        raise ConflictError("This account no longer requires initial MFA setup.")

    secret = _new_secret()
    now = utcnow()
    user.mfa_pending_secret_enc = encrypt_secret(secret)
    user.mfa_pending_expires_at = min(_as_utc(challenge.expires_at), now + MFA_ENROLLMENT_TTL)
    user.mfa_pending_attempts = 0
    await session.commit()
    return MfaEnrollmentRead(
        secret=secret,
        otpauth_uri=_totp_uri(secret, user.email),
        expires_at=user.mfa_pending_expires_at,
    )


async def verify_login_challenge(
    session: AsyncSession,
    *,
    challenge_id: str,
    code: str,
    metadata: dict[str, str | None] | None = None,
) -> TokenPair:
    token_hash = hashlib.sha256(challenge_id.encode()).hexdigest()
    challenge = await session.scalar(
        select(MfaChallenge)
        .where(MfaChallenge.token_hash == token_hash)
        .with_for_update()
    )
    if challenge is None:
        raise UnauthorizedError("This MFA challenge is not valid.", code="mfa_challenge_invalid")
    if challenge.used_at:
        raise ConflictError("This MFA challenge was already used.", code="mfa_challenge_used")
    if _as_utc(challenge.expires_at) <= utcnow():
        raise UnauthorizedError("This MFA challenge expired.", code="mfa_challenge_expired")
    if challenge.attempts >= MFA_MAX_ATTEMPTS:
        raise UnauthorizedError("This MFA challenge is locked.", code="mfa_challenge_locked")

    user = await session.scalar(
        select(User).where(User.id == challenge.user_id).with_for_update()
    )
    if user is None:
        raise UnauthorizedError("This account is no longer available.")
    if challenge.purpose == "setup":
        if not user.is_platform_admin or user.mfa_secret_enc:
            raise ConflictError("This account no longer requires initial MFA setup.")
        if (
            not user.mfa_pending_secret_enc
            or not user.mfa_pending_expires_at
            or _as_utc(user.mfa_pending_expires_at) <= utcnow()
        ):
            raise UnauthorizedError("MFA setup expired. Start the sign-in again.")
        secret = decrypt_secret(user.mfa_pending_secret_enc)
    elif challenge.purpose == "login" and user.mfa_secret_enc:
        secret = decrypt_secret(user.mfa_secret_enc)
    else:
        raise UnauthorizedError("Two-factor authentication is no longer enabled.")
    membership = await session.scalar(
        select(Membership).where(
            Membership.user_id == user.id,
            Membership.tenant_id == challenge.tenant_id,
            Membership.status == MembershipStatus.ACTIVE,
        )
    )
    if membership is None:
        raise UnauthorizedError("Your workspace access has ended.")
    tenant = await session.get(Tenant, challenge.tenant_id)
    if tenant is None:
        raise UnauthorizedError("The workspace is no longer available.")
    # Platform admins can complete MFA on suspended tenants to investigate/reactivate.
    # Regular members are blocked by _ensure_tenant_usable. This asymmetry is intentional.
    if not user.is_platform_admin:
        auth_service._ensure_tenant_usable(tenant)
    auth_service._ensure_user_active(user)
    counter = _totp_counter(secret, code, last_counter=user.mfa_last_counter)
    if counter is None:
        challenge.attempts += 1
        if challenge.attempts >= MFA_MAX_ATTEMPTS and challenge.purpose == "setup":
            user.mfa_pending_secret_enc = None
            user.mfa_pending_expires_at = None
            user.mfa_pending_attempts = 0
        await session.commit()
        if challenge.attempts >= MFA_MAX_ATTEMPTS:
            raise UnauthorizedError("This MFA challenge is locked.", code="mfa_challenge_locked")
        raise UnauthorizedError(
            "That authentication code is not valid.",
            code="mfa_code_invalid",
            details={"attempts_left": MFA_MAX_ATTEMPTS - challenge.attempts},
        )

    now = utcnow()
    challenge.used_at = now
    if challenge.purpose == "setup":
        user.mfa_secret_enc = user.mfa_pending_secret_enc
        user.mfa_enabled_at = now
        user.mfa_pending_secret_enc = None
        user.mfa_pending_expires_at = None
        user.mfa_pending_attempts = 0
    user.mfa_last_counter = counter
    user.last_login_at = now
    settings = get_settings()
    meta = _meta(metadata)
    auth_session = AuthSession(
        user_id=user.id,
        tenant_id=challenge.tenant_id,
        user_agent=meta.get("user_agent"),
        ip_address=meta.get("ip_address"),
        last_used_at=now,
        expires_at=now + timedelta(days=settings.refresh_token_expire_days),
    )
    session.add(auth_session)
    if challenge.purpose == "setup":
        await audit_service.record(
            session,
            tenant_id=challenge.tenant_id,
            action="security.mfa_enabled",
            actor_id=user.id,
            entity_type="user",
            entity_id=user.id,
            ip_address=meta.get("ip_address"),
            user_agent=meta.get("user_agent"),
            request_id=meta.get("request_id"),
        )
    await audit_service.record(
        session,
        tenant_id=challenge.tenant_id,
        action="auth.login",
        actor_id=user.id,
        entity_type="user",
        entity_id=user.id,
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    await session.refresh(auth_session)

    principal = Principal(
        user=user,
        tenant=tenant,
        membership=membership,
        auth_session_id=auth_session.id,
    )
    return await auth_service.build_token_pair(
        session,
        principal,
        auth_session_id=auth_session.id,
    )


async def change_password(
    session: AsyncSession,
    principal: Principal,
    *,
    current_password: str,
    new_password: str,
    metadata: dict[str, str | None] | None = None,
) -> tuple[datetime, int]:
    user = await session.scalar(select(User).where(User.id == principal.user_id).with_for_update())
    if user is None or not verify_password(current_password, user.password_hash):
        raise UnauthorizedError(
            "The current password is not correct.", code="current_password_invalid"
        )
    if verify_password(new_password, user.password_hash):
        raise BadRequestError("Choose a new password different from your current password.")

    user.password_hash = hash_password(new_password)
    now = utcnow()
    other_sessions = list(
        (
            await session.scalars(
                select(AuthSession)
                .where(
                    AuthSession.user_id == principal.user_id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.id != principal.auth_session_id,
                )
                .with_for_update()
            )
        ).all()
    )
    for auth_session in other_sessions:
        auth_session.revoked_at = now

    meta = _meta(metadata)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="security.password_changed",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=principal.user_id,
        after_data={"revoked_sessions": len(other_sessions)},
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    return now, len(other_sessions)


def _device_label(user_agent: str | None) -> str:
    value = user_agent or ""
    browser = (
        "Edge"
        if "Edg/" in value
        else "Firefox"
        if "Firefox/" in value
        else "Chrome"
        if "Chrome/" in value
        else "Safari"
        if "Safari/" in value
        else "Browser"
    )
    platform = (
        "Windows"
        if "Windows" in value
        else "macOS"
        if "Mac OS X" in value
        else "Android"
        if "Android" in value
        else "iOS"
        if "iPhone" in value or "iPad" in value
        else "desktop"
    )
    return f"{browser} on {platform}"


async def list_sessions(
    session: AsyncSession, principal: Principal
) -> list[SessionRead]:
    now = utcnow()
    records = list(
        (
            await session.scalars(
                select(AuthSession)
                .where(
                    AuthSession.user_id == principal.user_id,
                    AuthSession.tenant_id == principal.tenant_id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > now,
                )
                .order_by(AuthSession.last_used_at.desc())
            )
        ).all()
    )
    for record in records:
        if record.id == principal.auth_session_id:
            record.last_used_at = now
    await session.commit()
    return [
        SessionRead(
            id=record.id,
            device=_device_label(record.user_agent),
            user_agent=record.user_agent,
            ip_address=record.ip_address,
            created_at=record.created_at,
            last_used_at=record.last_used_at,
            expires_at=record.expires_at,
            current=record.id == principal.auth_session_id,
        )
        for record in records
    ]


async def revoke_session(
    session: AsyncSession,
    principal: Principal,
    session_id: uuid.UUID,
    *,
    metadata: dict[str, str | None] | None = None,
) -> tuple[bool, bool]:
    record = await session.scalar(
        select(AuthSession)
        .where(
            AuthSession.id == session_id,
            AuthSession.user_id == principal.user_id,
            AuthSession.tenant_id == principal.tenant_id,
        )
        .with_for_update()
    )
    if record is None:
        raise NotFoundError("Session not found.")
    current = record.id == principal.auth_session_id
    revoked = record.revoked_at is None
    if revoked:
        record.revoked_at = utcnow()
        meta = _meta(metadata)
        await audit_service.record(
            session,
            tenant_id=principal.tenant_id,
            action="security.session_revoked",
            actor_id=principal.user_id,
            entity_type="auth_session",
            entity_id=record.id,
            after_data={"current": current},
            ip_address=meta.get("ip_address"),
            user_agent=meta.get("user_agent"),
            request_id=meta.get("request_id"),
        )
        await session.commit()
    return revoked, current


async def revoke_all_sessions(
    session: AsyncSession,
    principal: Principal,
    *,
    keep_current: bool,
    metadata: dict[str, str | None] | None = None,
) -> int:
    stmt = select(AuthSession).where(
        AuthSession.user_id == principal.user_id,
        AuthSession.revoked_at.is_(None),
    )
    if keep_current:
        stmt = stmt.where(AuthSession.id != principal.auth_session_id)
    records = list((await session.scalars(stmt.with_for_update())).all())
    now = utcnow()
    for record in records:
        record.revoked_at = now

    meta = _meta(metadata)
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="security.sessions_revoked",
        actor_id=principal.user_id,
        entity_type="auth_session",
        after_data={"revoked_count": len(records), "kept_current": keep_current},
        ip_address=meta.get("ip_address"),
        user_agent=meta.get("user_agent"),
        request_id=meta.get("request_id"),
    )
    await session.commit()
    return len(records)
