from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.api.deps import client_meta, get_db, get_principal
from reyvo.core.tenancy import Principal
from reyvo.schemas.auth import TokenPair
from reyvo.schemas.security import (
    MfaCodeRequest,
    MfaEnrollmentRead,
    MfaLoginVerifyRequest,
    MfaSetupRequest,
    MfaStatusRead,
    PasswordChangeRead,
    PasswordChangeRequest,
    SessionRead,
    SessionRevokeAllRead,
    SessionRevokeAllRequest,
    SessionRevokeRead,
)
from reyvo.services import security_service

router = APIRouter(prefix="/auth", tags=["security"])


@router.post("/mfa/setup", response_model=MfaEnrollmentRead)
async def begin_required_mfa_setup(
    payload: MfaSetupRequest,
    session: AsyncSession = Depends(get_db),
) -> MfaEnrollmentRead:
    return await security_service.begin_required_mfa_setup(
        session,
        challenge_id=payload.challenge_id,
    )


@router.get("/mfa/status", response_model=MfaStatusRead)
async def get_mfa_status(
    principal: Principal = Depends(get_principal),
) -> MfaStatusRead:
    return security_service.mfa_status(principal)


@router.post("/mfa/enroll", response_model=MfaEnrollmentRead)
async def begin_mfa_enrollment(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> MfaEnrollmentRead:
    return await security_service.begin_mfa_enrollment(session, principal)


@router.post("/mfa/enroll/cancel", status_code=204)
async def cancel_mfa_enrollment(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> None:
    await security_service.cancel_mfa_enrollment(session, principal)


@router.post("/mfa/verify", response_model=MfaStatusRead)
async def verify_mfa_enrollment(
    payload: MfaCodeRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> MfaStatusRead:
    return await security_service.confirm_mfa_enrollment(
        session,
        principal,
        code=payload.code,
        metadata=client_meta(request),
    )


@router.post("/mfa/disable", response_model=MfaStatusRead)
async def disable_mfa(
    payload: MfaCodeRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> MfaStatusRead:
    return await security_service.disable_mfa(
        session,
        principal,
        code=payload.code,
        metadata=client_meta(request),
    )


@router.post("/mfa/challenge", response_model=TokenPair)
async def verify_mfa_login(
    payload: MfaLoginVerifyRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> TokenPair:
    return await security_service.verify_login_challenge(
        session,
        challenge_id=payload.challenge_id,
        code=payload.code,
        metadata=client_meta(request),
    )


@router.post("/password/change", response_model=PasswordChangeRead)
async def change_password(
    payload: PasswordChangeRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> PasswordChangeRead:
    changed_at, revoked_sessions = await security_service.change_password(
        session,
        principal,
        current_password=payload.current_password,
        new_password=payload.new_password,
        metadata=client_meta(request),
    )
    return PasswordChangeRead(changed_at=changed_at, revoked_sessions=revoked_sessions)


@router.get("/sessions", response_model=list[SessionRead])
async def list_sessions(
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> list[SessionRead]:
    return await security_service.list_sessions(session, principal)


@router.delete("/sessions/{session_id}", response_model=SessionRevokeRead)
async def revoke_session(
    session_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SessionRevokeRead:
    revoked, current = await security_service.revoke_session(
        session,
        principal,
        session_id,
        metadata=client_meta(request),
    )
    return SessionRevokeRead(revoked=revoked, current=current)


@router.post("/sessions/revoke-all", response_model=SessionRevokeAllRead)
async def revoke_all_sessions(
    payload: SessionRevokeAllRequest,
    request: Request,
    session: AsyncSession = Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> SessionRevokeAllRead:
    revoked_count = await security_service.revoke_all_sessions(
        session,
        principal,
        keep_current=payload.keep_current,
        metadata=client_meta(request),
    )
    return SessionRevokeAllRead(
        revoked_count=revoked_count,
        kept_current=payload.keep_current,
    )
