"""Bounce, complaint and unsubscribe reports from the sending relay.

The sender records the RFC Message-ID on every outbound message, so a relay
webhook can be matched back to the message, the enrollment and the contact.
Hard bounces suppress the address and stop the enrollment; soft bounces are
recorded for visibility and left to the sender's retry policy; complaints and
provider-reported unsubscribes suppress with their own reason.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.utils import normalize_email, utcnow
from reyvo.db.enums import (
    ContactStatus,
    EmailStatus,
    EnrollmentStatus,
    MemberRole,
    MessageDirection,
    MessageStatus,
    NotificationType,
    SuppressionReason,
)
from reyvo.db.models import CampaignEnrollment, Contact, Message, Suppression
from reyvo.schemas.email_event import EmailEventIn
from reyvo.services import audit_service, notification_service

HARD_BOUNCE_EVENTS = {"hard_bounce", "hardbounce", "bounce", "blocked", "invalid", "error"}
SOFT_BOUNCE_EVENTS = {"soft_bounce", "softbounce", "deferred"}
COMPLAINT_EVENTS = {"spam", "complaint", "marked_as_spam"}
UNSUBSCRIBE_EVENTS = {"unsubscribe", "unsubscribed"}

# A "spike" is this many hard bounces inside the window; one notification
# per workspace per window (dedupe in notification_service).
BOUNCE_SPIKE_THRESHOLD = 5
BOUNCE_SPIKE_WINDOW = timedelta(hours=1)


def event_key(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


async def _find_message(session: AsyncSession, message_id: str | None) -> Message | None:
    if not message_id:
        return None
    raw = message_id.strip()
    candidates = {raw, raw.strip("<>")}
    candidates.discard("")
    if not candidates:
        return None
    return await session.scalar(
        select(Message)
        .where(
            Message.direction == MessageDirection.OUTBOUND,
            or_(
                Message.provider_message_id.in_(candidates),
                Message.rfc_message_id.in_(candidates),
            ),
        )
        .order_by(Message.created_at.desc())
        .limit(1)
    )


async def _find_contact(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    email: str,
    enrollment: CampaignEnrollment | None,
) -> Contact | None:
    contact = await session.scalar(
        select(Contact).where(
            Contact.tenant_id == tenant_id,
            Contact.email_normalized == email,
        )
    )
    if contact is None and enrollment is not None:
        contact = await session.get(Contact, enrollment.contact_id)
    return contact


async def _suppress(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    email: str,
    reason: SuppressionReason,
    note: str | None,
) -> None:
    existing = await session.scalar(
        select(Suppression.id).where(
            Suppression.tenant_id == tenant_id,
            Suppression.email_normalized == email,
        )
    )
    if existing is not None:
        return
    session.add(
        Suppression(
            tenant_id=tenant_id,
            email_normalized=email,
            reason=reason,
            source="provider_webhook",
            note=(note or "")[:500] or None,
        )
    )


async def _maybe_notify_bounce_spike(session: AsyncSession, tenant_id: uuid.UUID) -> None:
    """Notify owners/admins when hard bounces cross the spike threshold."""

    count = int(
        await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.status == MessageStatus.BOUNCED,
                Message.failed_at >= utcnow() - BOUNCE_SPIKE_WINDOW,
            )
        )
        or 0
    )
    if count < BOUNCE_SPIKE_THRESHOLD:
        return
    await notification_service.notify(
        session,
        tenant_id=tenant_id,
        type=NotificationType.BOUNCE_SPIKE,
        title="Bounce spike",
        summary=f"{count} hard bounces in the last hour.",
        link="/app/mailboxes/health",
        roles={MemberRole.OWNER, MemberRole.ADMIN},
        dedupe=BOUNCE_SPIKE_WINDOW,
    )


async def record_event(session: AsyncSession, payload: EmailEventIn) -> dict[str, Any]:
    """Apply one relay report. Returns what happened so the route can echo it."""

    event = event_key(payload.event)
    email = normalize_email(str(payload.email))
    message = await _find_message(session, payload.message_id)
    if message is None:
        # Without a matched outbound message the tenant is unknown, so the
        # report is logged in ``webhook_events`` but changes nothing. This keeps
        # a shared relay from suppressing an address in every workspace.
        return {"matched": False, "event": event, "action": "unmatched"}

    tenant_id = message.tenant_id
    enrollment = (
        await session.get(CampaignEnrollment, message.enrollment_id)
        if message.enrollment_id is not None
        else None
    )
    contact = await _find_contact(session, tenant_id, email, enrollment)
    detail = payload.reason or f"{event} reported by the sending relay."
    action = "ignored"

    if event in HARD_BOUNCE_EVENTS:
        message.status = MessageStatus.BOUNCED
        message.failed_at = utcnow()
        message.error_code = "bounce_hard"
        message.error_detail = detail[:2_000]
        if enrollment is not None and enrollment.status in {
            EnrollmentStatus.ACTIVE,
            EnrollmentStatus.PAUSED,
        }:
            enrollment.status = EnrollmentStatus.STOPPED
            enrollment.next_send_at = None
            enrollment.stopped_reason = "bounce_hard"
        if contact is not None:
            contact.status = ContactStatus.BOUNCED
            contact.email_status = EmailStatus.INVALID
        await _suppress(
            session,
            tenant_id=tenant_id,
            email=email,
            reason=SuppressionReason.HARD_BOUNCE,
            note=detail,
        )
        action = "bounced"
        await _maybe_notify_bounce_spike(session, tenant_id)
    elif event in COMPLAINT_EVENTS:
        if contact is not None:
            contact.status = ContactStatus.UNSUBSCRIBED
        await _suppress(
            session,
            tenant_id=tenant_id,
            email=email,
            reason=SuppressionReason.COMPLAINT,
            note=detail,
        )
        action = "complaint"
    elif event in UNSUBSCRIBE_EVENTS:
        if contact is not None:
            contact.status = ContactStatus.UNSUBSCRIBED
        await _suppress(
            session,
            tenant_id=tenant_id,
            email=email,
            reason=SuppressionReason.UNSUBSCRIBE,
            note=detail,
        )
        action = "unsubscribed"
    elif event in SOFT_BOUNCE_EVENTS:
        # The sender's retry policy owns soft bounces; record the report only.
        action = "soft_bounce"

    await audit_service.record(
        session,
        tenant_id=tenant_id,
        action=f"email.{action}",
        actor_type="system",
        entity_type="message",
        entity_id=message.id,
        after_data={"event": event, "reason": detail[:200]},
    )
    await session.commit()
    return {"matched": True, "event": event, "action": action, "message_id": str(message.id)}
