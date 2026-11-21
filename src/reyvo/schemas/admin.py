from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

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


class AdminTenantUpdate(BaseModel):
    status: TenantStatus | None = None
    plan_code: str | None = None
    suspend: bool | None = None
    suspension_reason: str | None = Field(default=None, max_length=500)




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
