from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import client_meta, get_principal
from reyvo.core.exceptions import BadRequestError
from reyvo.core.security import decode_sso_state
from reyvo.core.tenancy import Principal
from reyvo.db.session import get_db
from reyvo.schemas.auth import (
    EmailChangeConfirmRequest,
    EmailChangeRead,
    EmailChangeRequest,
    LoginRequest,
    MeResponse,
    PasswordForgotRequest,
    PasswordResetRequest,
    ProfileUpdate,
    RefreshRequest,
    RegisterRequest,
    ResendVerificationRequest,
    TenantSummary,
    TokenPair,
    UserRead,
    VerifyRequest,
)
from reyvo.schemas.common import MessageResponse
from reyvo.schemas.security import LoginResponse, MfaLoginChallenge
from reyvo.schemas.sso import SSOAuthorizeResponse, SSOCallbackRequest
from reyvo.services import auth_service, security_service, sso_service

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


@router.patch("/me", response_model=UserRead)
@router.put("/profile", response_model=UserRead)
async def update_me(
    request: ProfileUpdate,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> UserRead:
    """Update the signed-in user's profile."""
    user = await auth_service.update_profile(session, principal, request)
    return UserRead.model_validate(user)


@router.post("/email-change", response_model=EmailChangeRead)
async def request_email_change(
    request: EmailChangeRequest,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> EmailChangeRead:
    """Start an email change. The new address is pending until its link is opened."""
    return await auth_service.request_email_change(session, principal, request)


@router.post("/email-change/confirm", response_model=UserRead)
async def confirm_email_change(
    request: EmailChangeConfirmRequest,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Confirm a pending email change with the single-use link token."""
    user = await auth_service.confirm_email_change(session, request.token)
    return UserRead.model_validate(user)


@router.delete("/email-change", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_email_change(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> None:
    """Discard a pending email change so the current address stays in place."""
    await auth_service.cancel_email_change(session, principal)


@router.post("/verify-email", response_model=UserRead)
async def verify_email(
    request: VerifyRequest,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Verify an email address with the single-use link token."""
    user = await auth_service.verify_email(session, request.token)
    return UserRead.model_validate(user)


@router.post("/verify", response_model=UserRead, include_in_schema=False)
async def verify_email_alias(
    request: VerifyRequest,
    session: AsyncSession = Depends(get_db),
) -> UserRead:
    """Backwards-compatible alias for ``POST /auth/verify-email``."""
    user = await auth_service.verify_email(session, request.token)
    return UserRead.model_validate(user)


@router.post("/resend-verification", response_model=MessageResponse)
async def resend_verification(
    request: ResendVerificationRequest,
    session: AsyncSession = Depends(get_db),
) -> MessageResponse:
    """Send a fresh verification link. The response never reveals whether the account exists."""
    await auth_service.resend_verification(session, request.email)
    return MessageResponse(
        message="If that address belongs to an account, a verification link is on its way."
    )


@router.post("/password/forgot", response_model=MessageResponse)
async def forgot_password(
    request: PasswordForgotRequest,
    session: AsyncSession = Depends(get_db),
) -> MessageResponse:
    """Request a 30-minute password-reset link. The response is deliberately generic."""
    await auth_service.request_password_reset(session, request.email)
    return MessageResponse(
        message="If that address belongs to an account, a reset link is on its way."
    )


@router.post("/password/reset", response_model=MessageResponse)
async def reset_password(
    request: PasswordResetRequest,
    session: AsyncSession = Depends(get_db),
) -> MessageResponse:
    """Set a new password with a single-use reset token and sign out every session."""
    await auth_service.reset_password(
        session, token=request.token, password=request.password
    )
    return MessageResponse(
        message="Your password has been reset. Sign in with the new password."
    )