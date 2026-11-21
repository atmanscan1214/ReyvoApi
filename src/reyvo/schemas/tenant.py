from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from reyvo.db.enums import MemberRole, TenantStatus
from reyvo.schemas.common import ORMModel


class LocalWindow(BaseModel):
    start: int = Field(default=9, ge=0, le=23)
    end: int = Field(default=17, ge=1, le=24)

    @model_validator(mode="after")
    def validate_order(self) -> LocalWindow:
        if self.start >= self.end:
            raise ValueError("The sending window end must be after its start.")
        return self


class DefaultSendingWindow(BaseModel):
    local_window: LocalWindow = Field(default_factory=LocalWindow)
    send_days: list[Literal["sun", "mon", "tue", "wed", "thu", "fri", "sat"]] = Field(
        default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"],
        min_length=1,
        max_length=7,
    )


class TenantRead(ORMModel):
    id: uuid.UUID
    name: str
    slug: str
    status: TenantStatus
    sending_paused_at: datetime | None = None
    plan_code: str
    timezone: str
    physical_address: dict[str, Any]
    settings: dict[str, Any]
    trial_ends_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class TenantUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=255)
    timezone: str | None = Field(default=None, max_length=64)
    physical_address: dict[str, Any] | None = None
    settings: dict[str, Any] | None = None

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Choose a valid IANA timezone.") from exc
        return value

    @field_validator("settings")
    @classmethod
    def validate_workspace_settings(
        cls, value: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if value is None:
            return value

        validated = dict(value)
        if "default_sending_window" in validated:
            validated["default_sending_window"] = DefaultSendingWindow.model_validate(
                validated["default_sending_window"]
            ).model_dump()

        if "default_daily_cap" in validated:
            cap = validated["default_daily_cap"]
            if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= 2_000:
                raise ValueError("The default daily cap must be between 1 and 2,000.")

        if "default_signature" in validated:
            signature = validated["default_signature"]
            if not isinstance(signature, str) or len(signature) > 5_000:
                raise ValueError("The default signature must be text of 5,000 characters or fewer.")

        if "chat_retention_days" in validated:
            days = validated["chat_retention_days"]
            if (
                isinstance(days, bool)
                or not isinstance(days, int)
                or days not in {30, 90, 180, 365}
            ):
                raise ValueError("Chat retention must be 30, 90, 180, or 365 days.")

        if "ai_drafting_enabled" in validated and not isinstance(
            validated["ai_drafting_enabled"], bool
        ):
            raise ValueError("AI drafting must be enabled or disabled.")

        return validated


class SendingPauseRequest(BaseModel):
    paused: bool
    reason: str | None = Field(default=None, max_length=500)


class MemberRead(BaseModel):
    membership_id: uuid.UUID
    user_id: uuid.UUID
    email: EmailStr
    full_name: str
    role: MemberRole
    status: str
    created_at: datetime


class MemberUpdate(BaseModel):
    role: MemberRole


class UsageRead(BaseModel):
    contacts: int
    companies: int
    campaigns: int
    active_campaigns: int
    messages_sent: int
    replies: int
    seats: int
    daily_send_cap: int


class AuditLogRead(ORMModel):
    id: uuid.UUID
    tenant_id: uuid.UUID | None
    actor_type: str
    actor_id: uuid.UUID | None
    action: str
    entity_type: str | None
    entity_id: uuid.UUID | None
    before_data: dict[str, Any] | None
    after_data: dict[str, Any] | None
    ip_address: str | None
    user_agent: str | None
    request_id: str | None
    created_at: datetime
