from __future__ import annotations

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class EmailEventIn(BaseModel):
    """A bounce, complaint or unsubscribe report from the sending relay.

    ``message-id`` is accepted as an alias so a Brevo webhook payload can be
    posted without reshaping it. ``event_id`` is optional; when the provider
    does not supply one it is derived from the event, message and recipient.
    """

    model_config = ConfigDict(populate_by_name=True)

    event: str = Field(min_length=1, max_length=60)
    email: EmailStr
    message_id: str | None = Field(default=None, max_length=998, alias="message-id")
    event_id: str | None = Field(default=None, max_length=255)
    reason: str | None = Field(default=None, max_length=2_000)
