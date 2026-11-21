"""Sender worker.

The HTTP API never sends bulk email inline. This module is the isolated process
boundary for the send loop. It claims due enrollments, renders each message,
enforces suppression and per-inbox caps, sends through the configured provider
(OAuth inbox or SMTP relay), persists the result and advances the enrollment.

Run with:

    python -m reyvo.workers.sender
"""

from __future__ import annotations

import asyncio
import html
import logging
import signal
from datetime import UTC, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from reyvo.core.config import get_settings
from reyvo.core.security import create_unsubscribe_token
from reyvo.core.tenancy import set_tenant_context
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    ApprovalStatus,
    CampaignStatus,
    ContactStatus,
    EmailAccountStatus,
    EnrollmentStatus,
    MemberRole,
    MessageDirection,
    MessageStatus,
    NotificationType,
    SubscriptionStatus,
    TenantStatus,
)
from reyvo.db.models import (
    Campaign,
    CampaignEnrollment,
    Contact,
    EmailAccount,
    Message,
    PlatformSettings,
    Subscription,
    Tenant,
)
from reyvo.db.session import build_engine, build_session_factory
from reyvo.integrations.email.base import EmailProviderError, OutboundEmail
from reyvo.services import (
    email_delivery,
    notification_service,
    outreach_service,
    suppression_service,
)

# Provider error codes that mean the mailbox itself can no longer
# authenticate — surfaced to owners/admins as an inbox-auth notification.
AUTH_FAILURE_CODES = {"account_reconnect_required", "smtp_auth_failed", "auth_failed"}

logger = logging.getLogger("reyvo.workers.sender")

_SEND_LIMIT = 100
_BLOCKED_CONTACT_STATUSES = {
    ContactStatus.UNSUBSCRIBED,
    ContactStatus.BOUNCED,
    ContactStatus.ARCHIVED,
}


def _due_query(tenant_id, limit: int):
    return (
        select(CampaignEnrollment)
        .join(Campaign, Campaign.id == CampaignEnrollment.campaign_id)
        .where(
            CampaignEnrollment.tenant_id == tenant_id,
            CampaignEnrollment.status == EnrollmentStatus.ACTIVE,
            CampaignEnrollment.next_send_at.is_not(None),
            CampaignEnrollment.next_send_at <= utcnow(),
            Campaign.status == CampaignStatus.ACTIVE,
        )
        .order_by(CampaignEnrollment.next_send_at)
        .limit(limit)
    )


async def find_due_enrollments(
    limit: int = _SEND_LIMIT,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> list[CampaignEnrollment]:
    """Return due enrollments across tenants.

    Kept for callers that only need the query. ``run_once`` uses the
    tenant-aware path below so row-level security stays effective.
    """

    engine = None
    if session_factory is None:
        engine = build_engine(get_settings())
        session_factory = build_session_factory(engine)
    try:
        async with session_factory() as session:
            stmt = (
                select(CampaignEnrollment)
                .join(Campaign, Campaign.id == CampaignEnrollment.campaign_id)
                .where(
                    CampaignEnrollment.status == EnrollmentStatus.ACTIVE,
                    CampaignEnrollment.next_send_at.is_not(None),
                    CampaignEnrollment.next_send_at <= utcnow(),
                    Campaign.status == CampaignStatus.ACTIVE,
                )
                .order_by(CampaignEnrollment.next_send_at)
                .limit(limit)
            )
            return list((await session.scalars(stmt)).all())
    finally:
        if engine is not None:
            await engine.dispose()


def _add_business_days(start: datetime, days: int) -> datetime:
    current = start
    remaining = max(0, days)
    while remaining:
        current += timedelta(days=1)
        if current.weekday() < 5:
            remaining -= 1
    return current


def _within_sending_window(campaign: Campaign, now: datetime) -> bool:
    window = campaign.sending_window or {}
    if not window:
        return True

    try:
        zone = ZoneInfo(campaign.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    local = now.astimezone(zone)

    send_days = window.get("send_days")
    if send_days:
        day_numbers = {
            "mon": 0,
            "tue": 1,
            "wed": 2,
            "thu": 3,
            "fri": 4,
            "sat": 5,
            "sun": 6,
        }
        try:
            allowed = {day_numbers[str(day).lower()] for day in send_days}
        except (KeyError, TypeError):
            return False
        if local.weekday() not in allowed:
            return False
    else:
        days = window.get("days")
        if days:
            try:
                allowed = {int(day) for day in days}
            except (TypeError, ValueError):
                allowed = set()
            if allowed and local.weekday() not in allowed:
                return False

    local_window = window.get("local_window") or {}
    start_hour = local_window.get("start", window.get("start_hour"))
    end_hour = local_window.get("end", window.get("end_hour"))
    try:
        if start_hour is not None and local.hour < int(start_hour):
            return False
        if end_hour is not None and local.hour >= int(end_hour):
            return False
    except (TypeError, ValueError):
        return False
    return True


def _workspace_signature(tenant: Tenant, account: EmailAccount) -> tuple[str, str]:
    if account.signature_html and account.signature_html.strip():
        return account.signature_html, outreach_service.strip_html(account.signature_html)

    settings = tenant.settings if isinstance(tenant.settings, dict) else {}
    signature = str(settings.get("default_signature") or "").strip()
    if not signature:
        return "", ""
    escaped_lines = "<br>".join(html.escape(line) for line in signature.splitlines())
    return f"<br><br>{escaped_lines}", f"\n\n{signature}"


async def _cap_reached(
    session: AsyncSession,
    campaign: Campaign,
    account: EmailAccount,
    now: datetime,
) -> bool:
    try:
        zone = ZoneInfo(campaign.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = UTC
    local_now = now.astimezone(zone)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    hour_start = local_now.replace(minute=0, second=0, microsecond=0).astimezone(UTC)

    account_daily = int(
        await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == campaign.tenant_id,
                Message.email_account_id == account.id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.status == MessageStatus.SENT,
                Message.sent_at >= day_start,
            )
        )
        or 0
    )
    if account_daily >= account.daily_cap:
        logger.info("Daily cap reached for inbox %s (%s).", account.id, account.daily_cap)
        return True

    account_hourly = int(
        await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == campaign.tenant_id,
                Message.email_account_id == account.id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.status == MessageStatus.SENT,
                Message.sent_at >= hour_start,
            )
        )
        or 0
    )
    if account_hourly >= account.hourly_cap:
        logger.info("Hourly cap reached for inbox %s (%s).", account.id, account.hourly_cap)
        return True

    campaign_daily = int(
        await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == campaign.tenant_id,
                Message.campaign_id == campaign.id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.status == MessageStatus.SENT,
                Message.sent_at >= day_start,
            )
        )
        or 0
    )
    if campaign_daily >= campaign.daily_cap:
        logger.info("Daily cap reached for campaign %s (%s).", campaign.id, campaign.daily_cap)
        return True
    return False


def _unsubscribe_footer(tenant: Tenant, contact: Contact) -> tuple[str, str]:
    token = create_unsubscribe_token(tenant_id=tenant.id, contact_id=contact.id)
    base_url = get_settings().app_public_url.rstrip("/")
    link = f"{base_url}/unsubscribe?token={quote(token)}"
    address = ", ".join(
        str(value) for value in (tenant.physical_address or {}).values() if value
    )
    sender = f"{tenant.name}" + (f", {address}" if address else "")

    html = (
        '<hr style="border:none;border-top:1px solid #ddd;margin:24px 0">'
        f'<p style="font-size:12px;color:#666">Sent by {sender}. '
        f'<a href="{link}">Unsubscribe</a> to stop receiving emails.</p>'
    )
    text = f"\n\n---\nSent by {sender}.\nUnsubscribe: {link}\n"
    return html, text


async def _threading_headers(
    session: AsyncSession, enrollment: CampaignEnrollment
) -> tuple[str | None, list[str]]:
    previous = await session.scalar(
        select(Message)
        .where(
            Message.enrollment_id == enrollment.id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.SENT,
        )
        .order_by(Message.sent_at.desc())
        .limit(1)
    )
    if previous is None or not previous.rfc_message_id:
        return None, []
    references = list(previous.references or [])
    references.append(previous.rfc_message_id)
    return previous.rfc_message_id, references


async def _stop_enrollment(
    session: AsyncSession,
    enrollment: CampaignEnrollment,
    reason: str,
) -> None:
    enrollment.status = EnrollmentStatus.STOPPED
    enrollment.next_send_at = None
    enrollment.stopped_reason = reason
    await session.commit()


def _retry_delay_seconds(attempts: int) -> int:
    """Exponential backoff for a failed attempt, capped at two hours."""

    base = max(1, get_settings().send_retry_backoff_seconds)
    return min(base * (2 ** max(0, attempts - 1)), 7_200)


async def _handle_send_failure(
    session: AsyncSession,
    enrollment: CampaignEnrollment,
    message: Message,
    exc: Exception,
    *,
    code: str,
    retryable: bool,
) -> None:
    """Record a failed attempt and either schedule a retry or stop the enrollment."""

    now = utcnow()
    max_attempts = max(1, get_settings().send_max_attempts)
    message.status = MessageStatus.FAILED
    message.failed_at = now
    message.error_code = code
    message.error_detail = str(exc)[:2_000]

    if retryable and message.attempts < max_attempts:
        delay = _retry_delay_seconds(message.attempts)
        enrollment.next_send_at = now + timedelta(seconds=delay)
        enrollment.stopped_reason = None
        await session.commit()
        logger.warning(
            "Send attempt %s/%s failed for enrollment %s (%s); retrying in %ss.",
            message.attempts,
            max_attempts,
            enrollment.id,
            code,
            delay,
        )
        return

    enrollment.status = EnrollmentStatus.ERROR
    enrollment.next_send_at = None
    enrollment.stopped_reason = code
    await session.commit()
    logger.warning(
        "Send failed for enrollment %s after %s attempt(s) (%s): %s",
        enrollment.id,
        message.attempts,
        code,
        exc,
    )


async def _send_enrollment(session: AsyncSession, enrollment: CampaignEnrollment) -> bool:
    await set_tenant_context(session, enrollment.tenant_id)
    now = utcnow()

    campaign = await session.scalar(
        select(Campaign).where(
            Campaign.id == enrollment.campaign_id,
            Campaign.tenant_id == enrollment.tenant_id,
        )
    )
    if (
        campaign is None
        or campaign.status != CampaignStatus.ACTIVE
        or campaign.approval_status != ApprovalStatus.APPROVED
    ):
        return False

    contact = await session.get(Contact, enrollment.contact_id)
    if contact is None or contact.tenant_id != enrollment.tenant_id:
        await _stop_enrollment(session, enrollment, "contact_missing")
        return False
    if contact.status in _BLOCKED_CONTACT_STATUSES:
        await _stop_enrollment(session, enrollment, f"contact_{contact.status.value}")
        return False
    if await suppression_service.is_suppressed(
        session, enrollment.tenant_id, contact.email_normalized
    ):
        await _stop_enrollment(session, enrollment, "suppressed")
        return False

    account = None
    if enrollment.email_account_id is not None:
        account = await session.get(EmailAccount, enrollment.email_account_id)
    if account is None or account.tenant_id != enrollment.tenant_id:
        account = await session.scalar(
            select(EmailAccount).where(
                EmailAccount.tenant_id == enrollment.tenant_id,
                EmailAccount.status == EmailAccountStatus.CONNECTED,
                EmailAccount.is_paused.is_(False),
            )
        )
    if account is None:
        logger.warning(
            "No connected sending inbox for tenancy %s; leaving enrollment %s queued.",
            enrollment.tenant_id,
            enrollment.id,
        )
        return False
    if account.status != EmailAccountStatus.CONNECTED:
        logger.warning("Inbox %s is not connected; skipping send.", account.id)
        return False
    if account.is_paused:
        logger.warning("Inbox %s is paused; skipping send.", account.id)
        return False

    if not _within_sending_window(campaign, now):
        return False
    if await _cap_reached(session, campaign, account, now):
        return False

    step = next(
        (item for item in campaign.steps if item.step_order == enrollment.current_step_order),
        None,
    )
    if step is None:
        enrollment.status = EnrollmentStatus.COMPLETED
        enrollment.next_send_at = None
        await session.commit()
        return False
    if step.approval_status != ApprovalStatus.APPROVED:
        return False

    try:
        composed = await outreach_service.compose_enrollment_message(session, enrollment)
    except Exception:
        logger.exception("Failed to render enrollment %s", enrollment.id)
        await _stop_enrollment(session, enrollment, "render_failed")
        return False

    tenant = await session.get(Tenant, enrollment.tenant_id)
    if tenant is None:
        await _stop_enrollment(session, enrollment, "tenant_missing")
        return False

    footer_html, footer_text = _unsubscribe_footer(tenant, contact)
    signature_html, signature_text = _workspace_signature(tenant, account)
    in_reply_to, references = await _threading_headers(session, enrollment)
    outbound = OutboundEmail(
        to_email=contact.email_normalized,
        subject=composed.subject,
        body_html=composed.body_html + signature_html + footer_html,
        body_text=(composed.body_text or "") + signature_text + footer_text,
        from_name=account.from_name or account.display_name,
        reply_to=account.reply_to,
        in_reply_to=in_reply_to,
        references=references,
    )

    # Claim the enrollment before the network call so a second poll cannot
    # render and send the same step concurrently. A retry reuses the failed
    # message row so the attempt count spans the whole step.
    message = await session.scalar(
        select(Message)
        .where(
            Message.tenant_id == enrollment.tenant_id,
            Message.enrollment_id == enrollment.id,
            Message.step_id == step.id,
            Message.status == MessageStatus.FAILED,
        )
        .order_by(Message.scheduled_at.desc().nulls_last())
        .limit(1)
    )
    if message is None:
        message = Message(
            tenant_id=enrollment.tenant_id,
            campaign_id=campaign.id,
            enrollment_id=enrollment.id,
            step_id=step.id,
            email_account_id=account.id,
            direction=MessageDirection.OUTBOUND,
            provider=account.provider,
            subject=composed.subject,
            body_html=outbound.body_html,
            body_text=outbound.body_text,
            status=MessageStatus.SENDING,
            scheduled_at=enrollment.next_send_at or now,
            attempts=1,
            ai_metadata=composed.ai_metadata(),
        )
        session.add(message)
    else:
        message.status = MessageStatus.SENDING
        message.email_account_id = account.id
        message.provider = account.provider
        message.subject = composed.subject
        message.body_html = outbound.body_html
        message.body_text = outbound.body_text
        message.scheduled_at = enrollment.next_send_at or now
        message.failed_at = None
        message.error_code = None
        message.error_detail = None
        message.attempts += 1
    enrollment.next_send_at = None
    await session.commit()

    try:
        result = await email_delivery.deliver_email(session, account, outbound)
    except EmailProviderError as exc:
        await _handle_send_failure(
            session,
            enrollment,
            message,
            exc,
            code=exc.code,
            retryable=exc.retryable,
        )
        if exc.code in AUTH_FAILURE_CODES:
            await notification_service.notify(
                session,
                tenant_id=enrollment.tenant_id,
                type=NotificationType.INBOX_AUTH_FAILURE,
                title="Mailbox needs attention",
                summary=(
                    f"Mailbox {account.email} failed authentication "
                    f"({exc.code}); reconnect it to keep sending."
                ),
                link=f"/app/mailboxes/{account.id}",
                roles={MemberRole.OWNER, MemberRole.ADMIN},
                dedupe=timedelta(hours=24),
            )
            await session.commit()
        return False
    except Exception as exc:
        logger.exception("Unexpected send error for enrollment %s", enrollment.id)
        await _handle_send_failure(
            session,
            enrollment,
            message,
            exc,
            code="send_error",
            retryable=True,
        )
        return False

    sent_at = utcnow()
    message.status = MessageStatus.SENT
    message.sent_at = sent_at
    message.provider_message_id = result.provider_message_id
    message.provider_thread_id = result.provider_thread_id
    message.rfc_message_id = result.rfc_message_id
    message.error_code = None
    message.error_detail = None

    contact.last_contacted_at = sent_at
    if contact.status == ContactStatus.NEW:
        contact.status = ContactStatus.CONTACTED
    enrollment.last_message_at = sent_at

    next_step = next(
        (item for item in campaign.steps if item.step_order > enrollment.current_step_order),
        None,
    )
    if next_step is None:
        enrollment.status = EnrollmentStatus.COMPLETED
        enrollment.next_send_at = None
    else:
        enrollment.current_step_order = next_step.step_order
        enrollment.next_send_at = _add_business_days(sent_at, next_step.delay_business_days)

    await session.commit()
    return True


async def run_once(*, session_factory: async_sessionmaker[AsyncSession] | None = None) -> int:
    settings = get_settings()
    if not settings.outbound_sending_enabled:
        logger.warning("Outbound sending is disabled (OUTBOUND_SENDING_ENABLED=false).")
        return 0

    engine = None
    if session_factory is None:
        engine = build_engine(settings)
        session_factory = build_session_factory(engine)
    sent = 0
    try:
        async with session_factory() as session:
            platform_settings = await session.scalar(select(PlatformSettings).limit(1))
            if platform_settings is not None and platform_settings.kill_switch_enabled:
                logger.warning("Platform kill switch is on; skipping all sends.")
                return 0

            tenant_ids = list(
                (
                    await session.scalars(
                        select(Tenant.id)
                        .outerjoin(Subscription, Subscription.tenant_id == Tenant.id)
                        .where(
                            Tenant.sending_paused_at.is_(None),
                            or_(
                                Tenant.status.in_(
                                    [TenantStatus.TRIAL, TenantStatus.ACTIVE]
                                ),
                                and_(
                                    Tenant.status == TenantStatus.PAST_DUE,
                                    Subscription.status == SubscriptionStatus.PAST_DUE,
                                    Subscription.grace_period_ends_at > utcnow(),
                                ),
                            )
                        )
                    )
                ).all()
            )
            for tenant_id in tenant_ids:
                await set_tenant_context(session, tenant_id)
                due = list(
                    (await session.scalars(_due_query(tenant_id, _SEND_LIMIT))).all()
                )
                for enrollment in due:
                    try:
                        if await _send_enrollment(session, enrollment):
                            sent += 1
                    except Exception:
                        logger.exception(
                            "Sender iteration failed for enrollment %s", enrollment.id
                        )
                        await session.rollback()
                        # Objects are expired after rollback; move to the next
                        # tenant rather than touching them again in this pass.
                        break
    finally:
        if engine is not None:
            await engine.dispose()
    return sent


async def run_forever(interval_seconds: int = 30) -> None:
    stop = asyncio.Event()

    def request_stop(*_: object) -> None:
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except NotImplementedError:  # Windows
            signal.signal(sig, request_stop)

    logger.info("Sender worker started (interval=%ss)", interval_seconds)
    while not stop.is_set():
        try:
            count = await run_once()
            if count:
                logger.info("Sent %s email(s)", count)
        except Exception:
            logger.exception("Sender iteration failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue
    logger.info("Sender worker stopped")


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
