from __future__ import annotations

import uuid

import pytest
from reyvo.core.config import reset_settings, set_settings
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    ApprovalStatus,
    CampaignStatus,
    ContactStatus,
    EmailProvider,
    EnrollmentStatus,
    MessageDirection,
    MessageStatus,
    SuppressionReason,
)
from reyvo.db.models import (
    Campaign,
    CampaignEnrollment,
    Contact,
    Message,
    Suppression,
)
from sqlalchemy import func, select

MESSAGE_ID = "<bounce-1@reyvo.test>"
RECIPIENT = "bounce@target.com"


@pytest.fixture
def webhook_secret(app):
    set_settings(
        app.state.settings.model_copy(update={"email_webhook_secret": "test-webhook-secret"})
    )
    yield "test-webhook-secret"
    reset_settings()


async def _seed_sent_message(app, tokens) -> tuple[uuid.UUID, uuid.UUID]:
    tenant_id = uuid.UUID(tokens["tenant"]["id"])
    async with app.state.session_factory() as session:
        contact = Contact(
            tenant_id=tenant_id,
            first_name="Bo",
            full_name="Bo Bounce",
            email=RECIPIENT,
            email_normalized=RECIPIENT,
            status=ContactStatus.CONTACTED,
        )
        campaign = Campaign(
            tenant_id=tenant_id,
            name="Bounce campaign",
            status=CampaignStatus.ACTIVE,
            approval_status=ApprovalStatus.APPROVED,
            sending_window={},
        )
        session.add_all([contact, campaign])
        await session.flush()
        enrollment = CampaignEnrollment(
            tenant_id=tenant_id,
            campaign_id=campaign.id,
            contact_id=contact.id,
            status=EnrollmentStatus.ACTIVE,
            current_step_order=1,
            next_send_at=utcnow(),
        )
        session.add(enrollment)
        await session.flush()
        message = Message(
            tenant_id=tenant_id,
            campaign_id=campaign.id,
            enrollment_id=enrollment.id,
            direction=MessageDirection.OUTBOUND,
            provider=EmailProvider.SMTP,
            provider_message_id=MESSAGE_ID,
            rfc_message_id=MESSAGE_ID,
            subject="Hello",
            body_html="<p>Hello</p>",
            status=MessageStatus.SENT,
            sent_at=utcnow(),
            attempts=1,
        )
        session.add(message)
        await session.commit()
        return enrollment.id, message.id


def _headers(secret: str) -> dict[str, str]:
    return {"X-Reyvo-Webhook-Token": secret}


async def test_hard_bounce_suppresses_and_stops_enrollment(
    app, client, register_account, webhook_secret
):
    tokens = await register_account(email="bounce-owner@example.com")
    enrollment_id, message_id = await _seed_sent_message(app, tokens)

    response = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers(webhook_secret),
        json={
            "event": "hard_bounce",
            "email": RECIPIENT,
            "message-id": MESSAGE_ID,
            "reason": "550 5.1.1 no such user",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["duplicate"] is False
    assert body["action"] == "bounced"
    assert body["matched"] is True

    async with app.state.session_factory() as session:
        message = await session.get(Message, message_id)
        assert message is not None
        assert message.status == MessageStatus.BOUNCED
        assert message.error_code == "bounce_hard"
        assert message.failed_at is not None

        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.STOPPED
        assert enrollment.stopped_reason == "bounce_hard"
        assert enrollment.next_send_at is None

        contact = await session.scalar(
            select(Contact).where(Contact.email_normalized == RECIPIENT)
        )
        assert contact is not None
        assert contact.status == ContactStatus.BOUNCED

        suppression = await session.scalar(
            select(Suppression).where(Suppression.email_normalized == RECIPIENT)
        )
        assert suppression is not None
        assert suppression.reason == SuppressionReason.HARD_BOUNCE
        assert suppression.source == "provider_webhook"


async def test_soft_bounce_is_recorded_without_suppressing(
    app, client, register_account, webhook_secret
):
    tokens = await register_account(email="soft-owner@example.com")
    _, message_id = await _seed_sent_message(app, tokens)

    response = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers(webhook_secret),
        json={"event": "soft_bounce", "email": RECIPIENT, "message-id": MESSAGE_ID},
    )
    assert response.status_code == 200, response.text
    assert response.json()["action"] == "soft_bounce"

    async with app.state.session_factory() as session:
        message = await session.get(Message, message_id)
        assert message is not None
        assert message.status == MessageStatus.SENT
        count = await session.scalar(
            select(func.count())
            .select_from(Suppression)
            .where(Suppression.email_normalized == RECIPIENT)
        )
        assert count == 0


async def test_duplicate_delivery_is_idempotent(app, client, register_account, webhook_secret):
    tokens = await register_account(email="dupe-owner@example.com")
    await _seed_sent_message(app, tokens)
    payload = {
        "event": "hard_bounce",
        "email": RECIPIENT,
        "message-id": MESSAGE_ID,
        "event_id": "relay-event-1",
    }

    first = await client.post(
        "/api/v1/webhooks/email", headers=_headers(webhook_secret), json=payload
    )
    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    second = await client.post(
        "/api/v1/webhooks/email", headers=_headers(webhook_secret), json=payload
    )
    assert second.status_code == 200
    assert second.json()["duplicate"] is True

    async with app.state.session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Suppression)
            .where(Suppression.email_normalized == RECIPIENT)
        )
        assert count == 1


async def test_complaint_and_unsubscribe_use_their_own_reason(
    app, client, register_account, webhook_secret
):
    tokens = await register_account(email="complaint-owner@example.com")
    await _seed_sent_message(app, tokens)

    complaint = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers(webhook_secret),
        json={"event": "spam", "email": RECIPIENT, "message-id": MESSAGE_ID},
    )
    assert complaint.status_code == 200, complaint.text
    assert complaint.json()["action"] == "complaint"

    async with app.state.session_factory() as session:
        suppression = await session.scalar(
            select(Suppression).where(Suppression.email_normalized == RECIPIENT)
        )
        assert suppression is not None
        assert suppression.reason == SuppressionReason.COMPLAINT

    unsubscribe = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers(webhook_secret),
        json={
            "event": "unsubscribed",
            "email": RECIPIENT,
            "message-id": MESSAGE_ID,
            "event_id": "relay-event-2",
        },
    )
    assert unsubscribe.status_code == 200, unsubscribe.text
    assert unsubscribe.json()["action"] == "unsubscribed"


async def test_unmatched_report_is_logged_but_changes_nothing(
    app, client, register_account, webhook_secret
):
    tokens = await register_account(email="unmatched-owner@example.com")
    await _seed_sent_message(app, tokens)

    response = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers(webhook_secret),
        json={"event": "hard_bounce", "email": RECIPIENT, "message-id": "<unknown@reyvo.test>"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["matched"] is False

    async with app.state.session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Suppression)
            .where(Suppression.email_normalized == RECIPIENT)
        )
        assert count == 0


async def test_webhook_rejects_bad_token(client, webhook_secret):
    response = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers("wrong-secret"),
        json={"event": "hard_bounce", "email": RECIPIENT, "message-id": MESSAGE_ID},
    )
    assert response.status_code == 401


async def test_webhook_is_unavailable_until_configured(client):
    response = await client.post(
        "/api/v1/webhooks/email",
        headers=_headers("anything"),
        json={"event": "hard_bounce", "email": RECIPIENT, "message-id": MESSAGE_ID},
    )
    assert response.status_code == 503
