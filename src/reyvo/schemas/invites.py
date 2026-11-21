from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, EmailStr, Field

from reyvo.db.enums import MemberRole


class InvitationCreate(BaseModel):
    email: EmailStr
    role: MemberRole = MemberRole.MEMBER


class InvitationRead(BaseModel):
    id: uuid.UUID
    email: EmailStr
    role: MemberRole
    status: str
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None = None
    inviter_name: str | None = None


class InvitationActionRead(InvitationRead):
    invite_url: str
    delivery_status: str


class PublicInvitationRead(BaseModel):
    token: str
    email: EmailStr
    role: MemberRole
    tenant_name: str
    inviter_name: str | None = None
    status: str
    created_at: datetime
    expires_at: datetime
    accepted_at: datetime | None = None
    account_exists: bool = False


class InvitationAccept(BaseModel):
    full_name: str | None = Field(default=None, max_length=255)
    password: str = Field(min_length=12, max_length=256)
