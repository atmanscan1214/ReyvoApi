from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from reyvo.db.enums import NotificationType
from reyvo.schemas.common import ORMModel

DigestChoice = Literal["off", "daily", "weekly"]


class NotificationRead(ORMModel):
    """A single notification.

    Only a title, a one-line summary and an app link — by design there is no
    message-content field, so no email built from this row can include one.
    """

    id: uuid.UUID
    type: NotificationType
    title: str
    summary: str
    link: str
    read_at: datetime | None
    email_status: str | None
    created_at: datetime


class UnreadCountRead(BaseModel):
    count: int


class ReadAllRead(BaseModel):
    updated: int


class NotificationChannels(BaseModel):
    in_app: bool = True
    email: bool = True


class PreferencesRead(BaseModel):
    """Tenant defaults, the user's overrides, and the effective result."""

    tenant_defaults: dict[str, NotificationChannels]
    user_overrides: dict[str, NotificationChannels]
    effective: dict[str, NotificationChannels]
    digest: DigestChoice


class PreferencesSave(BaseModel):
    channels: dict[str, NotificationChannels]
    digest: DigestChoice


class DefaultsRead(BaseModel):
    channels: dict[str, NotificationChannels]


class DefaultsSave(BaseModel):
    channels: dict[str, NotificationChannels]
