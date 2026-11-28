from __future__ import annotations

import smtplib
import uuid
from datetime import timedelta

import pytest
from reyvo.core.config import reset_settings, set_settings
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    ApprovalStatus,
    CampaignStatus,
    ContactStatus,
    EmailAccountStatus,
    EmailProvider,
    EnrollmentStatus,
    MessageStatus,
)
from reyvo.db.models import (
    Campaign,
    CampaignEnrollment,
    CampaignStep,
    Contact,
    EmailAccount,
    Message,
    Tenant,
)
from reyvo.integrations.email.base import EmailProviderError, OutboundEmail, SendResult
from reyvo.integrations.email.smtp import SmtpAdapter
from reyvo.workers import sender
from sqlalchemy import select

SMTP_SETTINGS = {
    "smtp_host": "smtp-relay.brevo.com",
    "smtp_port": 587,
    "smtp_username": "c2be21001@smtp-brevo.com",
    "smtp_password": "test-key",
    "smtp_from_email": "sender@example.com",
    "smtp_from_name": "Reyvo Test",
    "smtp_starttls": True,
    "smtp_use_ssl": False,
    "outbound_sending_enabled": True,
}


class FakeSMTP:
    instances: list[FakeSMTP] = []
    send_error: Exception | None = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.context = context
        self.started_tls = False
        self.logged_in: tuple[str, str] | None = None
        self.message = None
        self.quit_called = False
        FakeSMTP.instances.append(self)

    def ehlo(self):
        return (250, b"ok")

    def starttls(self, context=None):
        self.started_tls = True
        return (220, b"ready")

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        if FakeSMTP.send_error is not None:
            raise FakeSMTP.send_error
        self.message = message
        return {}

    def quit(self):
        self.quit_called = True

    def close(self):
        pass


@pytest.fixture
def smtp_settings(app):
    settings = app.state.settings.model_copy(update=SMTP_SETTINGS)
    set_settings(settings)
    yield settings
    reset_settings()


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSMTP.instances = []
    FakeSMTP.send_error = None
    monkeypatch.setattr("reyvo.integrations.email.smtp.smtplib.SMTP", FakeSMTP)
    yield FakeSMTP
    FakeSMTP.send_error = None


async def test_smtp_adapter_uses_starttls_and_credentials(fake_smtp):
    from reyvo.core.config import Settings

    set_settings(Settings(environment="test", **SMTP_SETTINGS))
    try:
        adapter = SmtpAdapter()
        result = await adapter.send_email(
            access_token="",
            email=OutboundEmail(
                to_email="recipient@example.com",
                subject="Hello",
                body_html="<p>Hi there</p>",
                body_text="Hi there",
            ),
        )
    finally:
        reset_settings()

    connection = fake_smtp.instances[0]
    assert connection.host == "smtp-relay.brevo.com"
    assert connection.port == 587
    assert connection.started_tls is True
    assert connection.logged_in == ("c2be21001@smtp-brevo.com", "test-key")
    assert connection.quit_called is True
    assert connection.message["To"] == "recipient@example.com"
    assert connection.message["From"] == "Reyvo Test <sender@example.com>"
    assert result.rfc_message_id and result.rfc_message_id in connection.message["Message-ID"]


async def test_smtp_account_registration_and_test_send(
    client, register_account, auth_headers, smtp_settings, fake_smtp
):
    tokens = await register_account(email="smtp-owner@example.com")
    headers = auth_headers(tokens)
    # Registration now sends a verification email; only assert on the test send.
    fake_smtp.instances = []

    created = await client.post(
        "/api/v1/email-accounts/smtp",
        headers=headers,
        json={"from_name": "Reyvo Test"},
    )
    assert created.status_code == 201, created.text
    account = created.json()
    assert account["provider"] == "smtp"
    assert account["email"] == "sender@example.com"
    assert account["status"] == "connected"

    sent = await client.post(
        f"/api/v1/email-accounts/{account['id']}/test",
        headers=headers,
        json={"to_email": "recipient@example.com", "message": "Delivery check"},
    )
    assert sent.status_code == 200, sent.text
    assert sent.json()["ok"] is True
    assert fake_smtp.instances[0].message["Subject"] == "Reyvo test email"
    body = fake_smtp.instances[0].message.get_body(("plain",)).get_content()
    assert "Delivery check" in str(body)


@pytest.mark.parametrize(
    ("campaign_approval", "step_approval", "expected_sent"),
    [
        (ApprovalStatus.APPROVED, ApprovalStatus.APPROVED, 1),
        (ApprovalStatus.PENDING, ApprovalStatus.APPROVED, 0),
        (ApprovalStatus.APPROVED, ApprovalStatus.PENDING, 0),
    ],
)
async def test_sender_sends_due_enrollment_and_advances_it(
    app,
    register_account,
    smtp_settings,
    fake_smtp,
    campaign_approval,
    step_approval,
    expected_sent,
):
    tokens = await register_account(email="sender-owner@example.com")
    tenant_id = uuid.UUID(tokens["tenant"]["id"])
    # Discard the registration verification email so instance counts reflect sends only.
    fake_smtp.instances = []

    async with app.state.session_factory() as session:
        tenant = await session.get(Tenant, tenant_id)
        assert tenant is not None
        account = EmailAccount(
            tenant_id=tenant_id,
            provider=EmailProvider.SMTP,
            email="sender@example.com",
            from_name="Reyvo Test",
            status=EmailAccountStatus.CONNECTED,
            daily_cap=50,
            hourly_cap=25,
        )
        contact = Contact(
            tenant_id=tenant_id,
            first_name="Dana",
            last_name="Reyes",
            full_name="Dana Reyes",
            email="dana@example.com",
            email_normalized="dana@example.com",
            status=ContactStatus.NEW,
        )
        campaign = Campaign(
            tenant_id=tenant_id,
            name="SMTP test campaign",
            status=CampaignStatus.ACTIVE,
            approval_status=campaign_approval,
            daily_cap=200,
            sending_window={},
        )
        step = CampaignStep(
            tenant_id=tenant_id,
            campaign=campaign,
            step_order=1,
            delay_business_days=0,
            subject_template="Hello {{first_name}}",
            body_html_template="<p>Hi {{first_name}}, this is a test.</p>",
            body_text_template="Hi {{first_name}}, this is a test.",
            ai_generated=False,
            approval_status=step_approval,
        )
        session.add_all([account, contact, campaign, step])
        await session.flush()
        enrollment = CampaignEnrollment(
            tenant_id=tenant_id,
            campaign_id=campaign.id,
            contact_id=contact.id,
            email_account_id=account.id,
            status=EnrollmentStatus.ACTIVE,
            current_step_order=1,
            next_send_at=utcnow() - timedelta(minutes=1),
        )
        session.add(enrollment)
        await session.commit()
        enrollment_id = enrollment.id
        contact_id = contact.id

    sent = await sender.run_once(session_factory=app.state.session_factory)
    assert sent == expected_sent
    assert len(fake_smtp.instances) == expected_sent

    async with app.state.session_factory() as session:
        stored = await session.scalar(select(Message).where(Message.enrollment_id == enrollment_id))
        if expected_sent:
            assert stored is not None
            assert stored.status == MessageStatus.SENT
            assert stored.sent_at is not None
            assert "Unsubscribe" in stored.body_html
        else:
            assert stored is None

        stored_contact = await session.get(Contact, contact_id)
        assert stored_contact is not None
        assert stored_contact.status == (
            ContactStatus.CONTACTED if expected_sent else ContactStatus.NEW
        )

        stored_enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert stored_enrollment is not None
        assert stored_enrollment.status == (
            EnrollmentStatus.COMPLETED if expected_sent else EnrollmentStatus.ACTIVE
        )


async def test_sender_does_not_send_when_kill_switch_is_off(
    app, register_account, fake_smtp
):
    tokens = await register_account(email="disabled-owner@example.com")
    tenant_id = uuid.UUID(tokens["tenant"]["id"])
    # Discard the registration verification email so the kill switch assertion holds.
    fake_smtp.instances = []
    set_settings(
        app.state.settings.model_copy(
            update={**SMTP_SETTINGS, "outbound_sending_enabled": False}
        )
    )

    async with app.state.session_factory() as session:
        account = EmailAccount(
            tenant_id=tenant_id,
            provider=EmailProvider.SMTP,
            email="sender@example.com",
            status=EmailAccountStatus.CONNECTED,
        )
        contact = Contact(
            tenant_id=tenant_id,
            first_name="Dana",
            full_name="Dana Reyes",
            email="dana2@example.com",
            email_normalized="dana2@example.com",
        )
        campaign = Campaign(
            tenant_id=tenant_id,
            name="Disabled campaign",
            status=CampaignStatus.ACTIVE,
        )
        step = CampaignStep(
            tenant_id=tenant_id,
            campaign=campaign,
            step_order=1,
            subject_template="Hello",
            body_html_template="<p>Hello</p>",
        )
        session.add_all([account, contact, campaign, step])
        await session.flush()
        session.add(
            CampaignEnrollment(
                tenant_id=tenant_id,
                campaign_id=campaign.id,
                contact_id=contact.id,
                email_account_id=account.id,
                status=EnrollmentStatus.ACTIVE,
                current_step_order=1,
                next_send_at=utcnow() - timedelta(minutes=1),
            )
        )
        await session.commit()

    try:
        assert await sender.run_once(session_factory=app.state.session_factory) == 0
    finally:
        reset_settings()

    assert fake_smtp.instances == []


async def _seed_sendable_enrollment(
    app, tokens, *, email: str = "lead@example.com"
) -> uuid.UUID:
    tenant_id = uuid.UUID(tokens["tenant"]["id"])
    async with app.state.session_factory() as session:
        account = EmailAccount(
            tenant_id=tenant_id,
            provider=EmailProvider.SMTP,
            email="sender@example.com",
            from_name="Reyvo Test",
            status=EmailAccountStatus.CONNECTED,
            daily_cap=50,
            hourly_cap=25,
        )
        contact = Contact(
            tenant_id=tenant_id,
            first_name="Dana",
            full_name="Dana Reyes",
            email=email,
            email_normalized=email,
            status=ContactStatus.NEW,
        )
        campaign = Campaign(
            tenant_id=tenant_id,
            name="Retry campaign",
            status=CampaignStatus.ACTIVE,
            approval_status=ApprovalStatus.APPROVED,
            daily_cap=200,
            sending_window={},
        )
        step = CampaignStep(
            tenant_id=tenant_id,
            campaign=campaign,
            step_order=1,
            delay_business_days=0,
            subject_template="Hello {{first_name}}",
            body_html_template="<p>Hi {{first_name}}</p>",
            body_text_template="Hi {{first_name}}",
            ai_generated=False,
            approval_status=ApprovalStatus.APPROVED,
        )
        session.add_all([account, contact, campaign, step])
        await session.flush()
        enrollment = CampaignEnrollment(
            tenant_id=tenant_id,
            campaign_id=campaign.id,
            contact_id=contact.id,
            email_account_id=account.id,
            status=EnrollmentStatus.ACTIVE,
            current_step_order=1,
            next_send_at=utcnow() - timedelta(minutes=1),
        )
        session.add(enrollment)
        await session.commit()
        return enrollment.id


async def test_smtp_adapter_marks_4xx_as_retryable(fake_smtp):
    from reyvo.core.config import Settings

    set_settings(Settings(environment="test", **SMTP_SETTINGS))
    try:
        FakeSMTP.send_error = smtplib.SMTPResponseException(451, b"try again later")
        with pytest.raises(EmailProviderError) as error:
            await SmtpAdapter().send_email(
                access_token="",
                email=OutboundEmail(
                    to_email="recipient@example.com",
                    subject="Hello",
                    body_html="<p>Hi</p>",
                ),
            )
    finally:
        FakeSMTP.send_error = None
        reset_settings()

    assert error.value.retryable is True
    assert error.value.code == "smtp_transient"


async def test_smtp_adapter_marks_5xx_as_permanent(fake_smtp):
    from reyvo.core.config import Settings

    set_settings(Settings(environment="test", **SMTP_SETTINGS))
    try:
        FakeSMTP.send_error = smtplib.SMTPResponseException(550, b"unverified sender")
        with pytest.raises(EmailProviderError) as error:
            await SmtpAdapter().send_email(
                access_token="",
                email=OutboundEmail(
                    to_email="recipient@example.com",
                    subject="Hello",
                    body_html="<p>Hi</p>",
                ),
            )
    finally:
        FakeSMTP.send_error = None
        reset_settings()

    assert error.value.retryable is False
    assert error.value.code == "smtp_rejected"


async def test_sender_retries_transient_failure_then_succeeds(
    app, register_account, smtp_settings, monkeypatch
):
    tokens = await register_account(email="retry-owner@example.com")
    enrollment_id = await _seed_sendable_enrollment(app, tokens)

    calls = {"count": 0}

    async def flaky_delivery(session, account, email):
        calls["count"] += 1
        if calls["count"] == 1:
            raise EmailProviderError("relay busy", retryable=True, code="smtp_transient")
        return SendResult(provider_message_id="msg-1", rfc_message_id="<m1@example.com>")

    monkeypatch.setattr(sender.email_delivery, "deliver_email", flaky_delivery)

    assert await sender.run_once(session_factory=app.state.session_factory) == 0

    async with app.state.session_factory() as session:
        message = await session.scalar(
            select(Message).where(Message.enrollment_id == enrollment_id)
        )
        assert message is not None
        assert message.status == MessageStatus.FAILED
        assert message.attempts == 1
        assert message.error_code == "smtp_transient"

        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.ACTIVE
        assert enrollment.next_send_at is not None
        assert enrollment.next_send_at > utcnow().replace(tzinfo=None)
        enrollment.next_send_at = utcnow() - timedelta(seconds=1)
        await session.commit()

    assert await sender.run_once(session_factory=app.state.session_factory) == 1

    async with app.state.session_factory() as session:
        message = await session.scalar(
            select(Message).where(Message.enrollment_id == enrollment_id)
        )
        assert message is not None
        assert message.status == MessageStatus.SENT
        assert message.attempts == 2
        assert message.sent_at is not None

        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.COMPLETED


async def test_sender_stops_immediately_on_permanent_failure(
    app, register_account, smtp_settings, monkeypatch
):
    tokens = await register_account(email="permanent-owner@example.com")
    enrollment_id = await _seed_sendable_enrollment(app, tokens, email="bad@example.com")

    async def rejected_delivery(session, account, email):
        raise EmailProviderError("unverified sender", retryable=False, code="smtp_rejected")

    monkeypatch.setattr(sender.email_delivery, "deliver_email", rejected_delivery)

    assert await sender.run_once(session_factory=app.state.session_factory) == 0

    async with app.state.session_factory() as session:
        message = await session.scalar(
            select(Message).where(Message.enrollment_id == enrollment_id)
        )
        assert message is not None
        assert message.status == MessageStatus.FAILED
        assert message.attempts == 1
        assert message.error_code == "smtp_rejected"

        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.ERROR
        assert enrollment.next_send_at is None
        assert enrollment.stopped_reason == "smtp_rejected"


async def test_sender_gives_up_after_max_attempts(
    app, register_account, monkeypatch
):
    tokens = await register_account(email="exhausted-owner@example.com")
    enrollment_id = await _seed_sendable_enrollment(app, tokens, email="flaky@example.com")
    set_settings(
        app.state.settings.model_copy(
            update={**SMTP_SETTINGS, "send_max_attempts": 2, "send_retry_backoff_seconds": 1}
        )
    )

    async def always_transient(session, account, email):
        raise EmailProviderError("relay busy", retryable=True, code="smtp_transient")

    monkeypatch.setattr(sender.email_delivery, "deliver_email", always_transient)

    assert await sender.run_once(session_factory=app.state.session_factory) == 0

    async with app.state.session_factory() as session:
        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.ACTIVE
        enrollment.next_send_at = utcnow() - timedelta(seconds=1)
        await session.commit()

    assert await sender.run_once(session_factory=app.state.session_factory) == 0

    async with app.state.session_factory() as session:
        message = await session.scalar(
            select(Message).where(Message.enrollment_id == enrollment_id)
        )
        assert message is not None
        assert message.attempts == 2
        assert message.status == MessageStatus.FAILED

        enrollment = await session.get(CampaignEnrollment, enrollment_id)
        assert enrollment is not None
        assert enrollment.status == EnrollmentStatus.ERROR
        assert enrollment.next_send_at is None
