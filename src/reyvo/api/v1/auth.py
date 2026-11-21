from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import client_meta, get_principal
from reyvo.core.config import get_settings
from reyvo.core.exceptions import BadRequestError
from reyvo.core.security import create_access_token, create_refresh_token, decode_sso_state, utcnow
from reyvo.core.tenancy import Principal
from reyvo.db.enums import UserStatus
from reyvo.db.models import User
from reyvo.db.session import get_db
from reyvo.schemas.auth import (
    LoginRequest,
    MeResponse,
    ProfileUpdate,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TenantSummary,
    TokenPair,
    UserRead,
    VerifyRequest,
)
from reyvo.schemas.security import LoginResponse, MfaLoginChallenge
from reyvo.schemas.sso import SSOAuthorizeResponse, SSOCallbackRequest
from reyvo.services import audit_service, auth_service, security_service, sso_service

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/register", response_model=TokenPair, status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    payload: RegisterRequest,
    session: AsyncSession = Depends(get_db),
) -> TokenPair:
    principal = await auth_service.register(session, payload)
    return await auth_service.build_token_pair(session, principal, metadata=client_meta(request))


@router.post("/login", response_model=LoginResponse)
async def login(
    request: Request,
    payload: LoginRequest,
    session: AsyncSession = Depends(get_db),
) -> TokenPair | MfaLoginChallenge:
    principal = await auth_service.authenticate(session, payload)
    if principal.user.mfa_secret_enc or principal.user.is_platform_admin:
        return await security_service.create_login_challenge(
            session,
            principal,
            setup_required=principal.user.is_platform_admin
            and not principal.user.mfa_secret_enc,
            metadata=client_meta(request),
        )
    return await auth_service.build_token_pair(session, principal, metadata=client_meta(request))


@router.post("/refresh", response_model=TokenPair)
async def refresh(
    payload: RefreshRequest,
    session: AsyncSession = Depends(get_db),
) -> TokenPair:
    principal = await auth_service.refresh(session, refresh_token=payload.refresh_token)
    return await auth_service.build_token_pair(
        session,
        principal,
        auth_session_id=principal.auth_session_id,
    )


@router.get("/me", response_model=MeResponse)
async def me(principal: Principal = Depends(get_principal)) -> MeResponse:
    return MeResponse(
        user=UserRead.model_validate(principal.user),
        tenant=TenantSummary.model_validate(principal.tenant),
        role=principal.role,
    )


@router.get("/sso/authorize", response_model=SSOAuthorizeResponse)
async def sso_authorize(
    tenant_slug: str = Query(min_length=1, max_length=80),
    login_hint: str | None = Query(default=None, max_length=320),
    domain_hint: str | None = Query(default=None, max_length=255),
    return_to: str | None = Query(default=None, max_length=2048),
    session: AsyncSession = Depends(get_db),
) -> SSOAuthorizeResponse:
    return await sso_service.authorize(
        session,
        tenant_slug=tenant_slug,
        login_hint=login_hint,
        domain_hint=domain_hint,
        return_to=return_to,
    )


@router.get("/sso/callback", response_model=None)
async def sso_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> TokenPair | RedirectResponse:
    if error:
        raise BadRequestError(
            error_description or "The identity provider rejected the sign-in.",
            details={"workos_error": error},
        )
    if not code or not state:
        raise BadRequestError("The SSO callback is missing the code or state.")

    principal = await sso_service.complete_login(session, code=code, state=state)
    return_to = decode_sso_state(state).get("return_to")
    if principal.user.mfa_secret_enc or principal.user.is_platform_admin:
        challenge = await security_service.create_login_challenge(
            session,
            principal,
            setup_required=principal.user.is_platform_admin
            and not principal.user.mfa_secret_enc,
            metadata=client_meta(request),
        )
        if not return_to:
            return challenge
        fragment = urlencode(
            {
                "mfa_required": "true",
                "challenge_id": challenge.challenge_id,
                "setup_required": str(challenge.setup_required).lower(),
            }
        )
        return RedirectResponse(
            f"{return_to}#{fragment}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    token_pair = await auth_service.build_token_pair(
        session, principal, metadata=client_meta(request)
    )

    if not return_to:
        return token_pair

    fragment = urlencode(
        {
            "access_token": token_pair.access_token,
            "refresh_token": token_pair.refresh_token,
            "token_type": token_pair.token_type,
            "expires_in": token_pair.expires_in,
            "tenant": token_pair.tenant.slug,
        }
    )
    return RedirectResponse(f"{return_to}#{fragment}", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/sso/callback", response_model=LoginResponse)
async def sso_callback_post(
    request: Request,
    payload: SSOCallbackRequest,
    session: AsyncSession = Depends(get_db),
) -> TokenPair | MfaLoginChallenge:
    principal = await sso_service.complete_login(session, code=payload.code, state=payload.state)
    if principal.user.mfa_secret_enc or principal.user.is_platform_admin:
        return await security_service.create_login_challenge(
            session,
            principal,
            setup_required=principal.user.is_platform_admin
            and not principal.user.mfa_secret_enc,
            metadata=client_meta(request),
        )
    return await auth_service.build_token_pair(session, principal, metadata=client_meta(request))


@router.post("/verify", response_model=TokenPair)
async def verify_email(
    request: VerifyRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> TokenPair:
    """Verify the user's email address using a verification token."""
    user = await session.get(User, principal.user_id)
    if user is None:
        raise BadRequestError("User not found.")
    if user.status == UserStatus.VERIFIED:
        raise BadRequestError("Email already verified.")
    if request.token != user.verification_token:
        raise BadRequestError("Invalid verification token.")
    user.status = UserStatus.VERIFIED
    user.verified_at = utcnow()
    user.verification_token = None
    session.add(user)
    await audit_service.record(
        session,
        tenant_id=user.tenant_id,
        action="user.email_verified",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=user.id,
    )
    await session.commit()
    return await auth_service.build_token_pair(session, principal)


@router.post("/reset-password", response_model=TokenPair)
async def reset_password(
    request: ResetPasswordRequest,
    session: AsyncSession = Depends(get_db),
) -> TokenPair:
    """Reset the user's password using a reset token."""
    user = await session.get(User, request.user_id)
    if user is None:
        raise BadRequestError("User not found.")
    if user.status != UserStatus.VERIFIED:
        raise BadRequestError("User must be verified before resetting password.")
    if request.token != user.password_reset_token:
        raise BadRequestError("Invalid reset token.")
    # In a real implementation, would generate new password
    # For now, just build a token pair
    settings = get_settings()
    access_token = create_access_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
    )
    refresh_token = create_refresh_token(
        user_id=user.id,
        tenant_id=user.tenant_id,
    )
    return TokenPair(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.access_token_expire_minutes * 60,
        tenant={"id": user.tenant.id, "name": user.tenant.name},
    )


@router.put("/profile", response_model=UserRead)
async def update_profile(
    request: ProfileUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> UserRead:
    """Update the user's profile information."""
    user = await session.get(User, principal.user_id)
    if user is None:
        raise BadRequestError("User not found.")
    data = request.model_dump(exclude_unset=True)
    for field, value in data.items():
        setattr(user, field, value)
    session.add(user)
    await audit_service.record(
        session,
        tenant_id=user.tenant_id,
        action="user.profile_updated",
        actor_id=principal.user_id,
        entity_type="user",
        entity_id=user.id,
        after_data=data,
    )
    await session.commit()
    return UserRead.model_validate(user)