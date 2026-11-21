from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from reyvo.schemas.auth import TokenPair


class MfaLoginChallenge(BaseModel):
    mfa_required: bool = True
    setup_required: bool = False
    challenge_id: str
    expires_at: datetime


LoginResponse = TokenPair | MfaLoginChallenge


class MfaStatusRead(BaseModel):
    enabled: bool
    enabled_at: datetime | None
    pending: bool
    pending_expires_at: datetime | None


class MfaEnrollmentRead(BaseModel):
    secret: str
    otpauth_uri: str
    expires_at: datetime


class MfaCodeRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class MfaLoginVerifyRequest(MfaCodeRequest):
    challenge_id: str = Field(min_length=40, max_length=128)


class MfaSetupRequest(BaseModel):
    challenge_id: str = Field(min_length=40, max_length=128)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class PasswordChangeRead(BaseModel):
    changed_at: datetime
    revoked_sessions: int


class SessionRead(BaseModel):
    id: uuid.UUID
    device: str
    user_agent: str | None
    ip_address: str | None
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime
    current: bool


class SessionRevokeRead(BaseModel):
    revoked: bool
    current: bool


class SessionRevokeAllRequest(BaseModel):
    keep_current: bool = True


class SessionRevokeAllRead(BaseModel):
    revoked_count: int
    kept_current: bool
