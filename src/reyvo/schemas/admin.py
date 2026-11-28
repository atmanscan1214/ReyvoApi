from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, EmailStr, Field

from reyvo.db.enums import TenantStatus
from reyvo.schemas.common import ORMModel


class AdminTenantRead(ORMModel):
    id: uuid.UUID
    name: str
    slug: str
    status: TenantStatus
    plan_code: str
    timezone: str
    created_at: datetime
    updated_at: datetime
    trial_ends_at: datetime | None
    suspended_at: datetime | None = None
    suspension_reason: str | None = None
    suspension_by: uuid.UUID | None = None
    canceled_at: datetime | None = None
    cancellation_reason: str | None = None
    canceled_by: uuid.UUID | None = None


class AdminTenantUpdate(BaseModel):
    status: TenantStatus | None = None
    plan_code: str | None = None
    suspend: bool | None = None
    suspension_reason: str | None = Field(default=None, max_length=500)
    cancel: bool | None = None
    cancellation_reason: str | None = Field(default=None, max_length=500)


class AdminCreditRequest(BaseModel):
    amount_cents: int = Field(gt=0, le=10_000_000)
    reason: str = Field(min_length=5, max_length=500)


class AdminTenantOwner(BaseModel):
    id: uuid.UUID
    email: EmailStr
    full_name: str


class AdminTenantUsage(BaseModel):
    contacts: int
    companies: int
    campaigns: int
    active_campaigns: int
    messages_sent: int
    replies: int
    seats: int
    inboxes: int
    connected_inboxes: int


class AdminAbuseRead(BaseModel):
    hard_bounces: int
    complaints: int
    unsubscribes: int
    failed_messages: int
    sent_messages: int
    bounce_rate: float
    risk: str


class SupportAccessCreate(BaseModel):
    reason: str = Field(min_length=5, max_length=500)
    hours: int = Field(default=24, ge=1, le=168)


class SupportAccessRead(ORMModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    granted_by: uuid.UUID | None
    reason: str
    granted_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    revoked_by: uuid.UUID | None
    created_at: datetime


class AdminTenantProfile(AdminTenantRead):
    owner: AdminTenantOwner | None = None
    usage: AdminTenantUsage
    abuse: AdminAbuseRead
    mrr_cents: int
    subscription_status: str | None = None
    current_period_end: datetime | None = None
    credit_balance_cents: int = 0
    support_access: list[SupportAccessRead] = Field(default_factory=list)
    support_access_history: list[SupportAccessRead] = Field(default_factory=list)


class AdminOverviewTenant(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    status: TenantStatus
    plan_code: str
    owner_email: EmailStr | None = None
    contacts: int
    campaigns: int
    mrr_cents: int
    abuse_risk: str
    support_access: bool


class AdminOverview(BaseModel):
    tenants_total: int
    tenants_by_status: dict[str, int]
    contacts: int
    companies: int
    campaigns: int
    active_campaigns: int
    messages_sent: int
    replies: int
    inboxes: int
    connected_inboxes: int
    paused_inboxes: int
    mrr_cents: int
    active_support_grants: int
    abuse_risk_counts: dict[str, int]
    tenants: list[AdminOverviewTenant]


class SegmentRead(ORMModel):
    id: uuid.UUID
    name: str
    definition: dict[str, Any]
    created_at: datetime
    created_by: uuid.UUID | None


class TagRead(ORMModel):
    id: uuid.UUID
    name: str
    color: str | None
    description: str | None
    created_at: datetime
    created_by: uuid.UUID | None


class SegmentCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    definition: dict[str, Any] = Field(default_factory=dict)


class TagCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    color: str | None = Field(default=None, max_length=7)  # hex color without #
    description: str | None = None
class SendingControlsRead(BaseModel):
    kill_switch_enabled: bool
    kill_switch_reason: str | None = None
    kill_switch_updated_by: uuid.UUID | None = None
    kill_switch_updated_at: datetime | None = None


class KillSwitchRequest(BaseModel):
    enabled: bool
    reason: str | None = Field(default=None, max_length=500)
