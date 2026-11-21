from __future__ import annotations

from fastapi import APIRouter, Depends, Path
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.db.session import get_db
from reyvo.schemas.invites import InvitationAccept, PublicInvitationRead
from reyvo.services import invitation_service

router = APIRouter(prefix="/invites", tags=["invites"])


@router.get("/{token}", response_model=PublicInvitationRead)
async def get_invitation(
    token: str = Path(max_length=128),
    session: AsyncSession = Depends(get_db),
) -> PublicInvitationRead:
    return await invitation_service.get_public_invitation(session, token)


@router.post("/{token}/accept", response_model=PublicInvitationRead)
async def accept_invitation(
    payload: InvitationAccept,
    token: str = Path(max_length=128),
    session: AsyncSession = Depends(get_db),
) -> PublicInvitationRead:
    return await invitation_service.accept_invitation(session, token, payload)
