from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    CampaignStatus,
    ContactStatus,
    MessageDirection,
    MessageStatus,
    OpportunityStage,
    ReplyCategory,
    TaskStatus,
)
from reyvo.db.models import (
    Campaign,
    Company,
    Contact,
    EmailAccount,
    Message,
    Opportunity,
    Reply,
    Task,
)
from reyvo.schemas.dashboard import (
    CampaignPerformance,
    DashboardSummary,
    ReportsSummary,
)
from reyvo.services.opportunity_service import pipeline_summary


async def summary(
    session: AsyncSession,
    tenant_id: uuid.UUID,
) -> DashboardSummary:
    now = utcnow()
    since_7d = now - timedelta(days=7)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)

    async def scalar(query) -> int:
        return int(await session.scalar(query) or 0)

    contacts_total = await scalar(
        select(func.count()).select_from(Contact).where(Contact.tenant_id == tenant_id)
    )
    contacts_new = await scalar(
        select(func.count())
        .select_from(Contact)
        .where(Contact.tenant_id == tenant_id, Contact.status == ContactStatus.NEW)
    )
    companies_total = await scalar(
        select(func.count()).select_from(Company).where(Company.tenant_id == tenant_id)
    )
    campaigns_total = await scalar(
        select(func.count()).select_from(Campaign).where(Campaign.tenant_id == tenant_id)
    )
    campaigns_active = await scalar(
        select(func.count())
        .select_from(Campaign)
        .where(Campaign.tenant_id == tenant_id, Campaign.status == CampaignStatus.ACTIVE)
    )
    messages_sent_total = await scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.tenant_id == tenant_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.SENT,
        )
    )
    messages_sent_7d = await scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.tenant_id == tenant_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.SENT,
            Message.sent_at >= since_7d,
        )
    )
    sent_today = await scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.tenant_id == tenant_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.status == MessageStatus.SENT,
            Message.sent_at >= start_of_day,
        )
    )
    replies_total = await scalar(
        select(func.count()).select_from(Reply).where(Reply.tenant_id == tenant_id)
    )
    replies_7d = await scalar(
        select(func.count())
        .select_from(Reply)
        .where(Reply.tenant_id == tenant_id, Reply.created_at >= since_7d)
    )
    positive_replies_7d = await scalar(
        select(func.count())
        .select_from(Reply)
        .where(
            Reply.tenant_id == tenant_id,
            Reply.created_at >= since_7d,
            Reply.category == ReplyCategory.POSITIVE,
        )
    )
    meetings = await scalar(
        select(func.count())
        .select_from(Opportunity)
        .where(Opportunity.tenant_id == tenant_id, Opportunity.stage == OpportunityStage.MEETING)
    )
    opportunities_open = await scalar(
        select(func.count())
        .select_from(Opportunity)
        .where(
            Opportunity.tenant_id == tenant_id,
            Opportunity.stage.notin_({OpportunityStage.WON, OpportunityStage.NOT_INTERESTED}),
        )
    )
    pipeline_value_cents = int(
        await session.scalar(
            select(func.coalesce(func.sum(Opportunity.value_cents), 0)).where(
                Opportunity.tenant_id == tenant_id,
                Opportunity.stage.notin_({OpportunityStage.WON, OpportunityStage.NOT_INTERESTED}),
            )
        )
        or 0
    )
    tasks_open = await scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.tenant_id == tenant_id, Task.status == TaskStatus.OPEN)
    )
    daily_send_cap = int(
        await session.scalar(
            select(func.coalesce(func.sum(EmailAccount.daily_cap), 0)).where(
                EmailAccount.tenant_id == tenant_id
            )
        )
        or 0
    )

    top_stmt = (
        select(
            Message.campaign_id,
            Campaign.name,
            Campaign.status,
            func.count(Message.id).label("sent"),
        )
        .join(Campaign, Campaign.id == Message.campaign_id)
        .where(
            Message.tenant_id == tenant_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.campaign_id.is_not(None),
        )
        .group_by(Message.campaign_id, Campaign.name, Campaign.status)
        .order_by(func.count(Message.id).desc())
        .limit(5)
    )
    reply_counts = dict(
        (
            await session.execute(
                select(Reply.campaign_id, func.count())
                .where(Reply.tenant_id == tenant_id, Reply.campaign_id.is_not(None))
                .group_by(Reply.campaign_id)
            )
        ).all()
    )
    top_campaigns = [
        CampaignPerformance(
            campaign_id=str(row[0]),
            name=row[1],
            status=row[2].value if hasattr(row[2], "value") else str(row[2]),
            sent=int(row[3]),
            replies=int(reply_counts.get(row[0], 0)),
        )
        for row in (await session.execute(top_stmt)).all()
    ]

    return DashboardSummary(
        contacts_total=contacts_total,
        contacts_new=contacts_new,
        companies_total=companies_total,
        campaigns_total=campaigns_total,
        campaigns_active=campaigns_active,
        messages_sent_total=messages_sent_total,
        messages_sent_7d=messages_sent_7d,
        replies_total=replies_total,
        replies_7d=replies_7d,
        positive_replies_7d=positive_replies_7d,
        meetings=meetings,
        opportunities_open=opportunities_open,
        pipeline_value_cents=pipeline_value_cents,
        tasks_open=tasks_open,
        daily_send_cap=daily_send_cap,
        sent_today=sent_today,
        as_of=now.date(),
        pipeline=await pipeline_summary(session, tenant_id),
        top_campaigns=top_campaigns,
    )


async def reports(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    period_days: int = 30,
    timezone: str = "UTC",
) -> ReportsSummary:
    """Aggregate reports for a date range.

    Parameters
    ----------
    period_days: int
        Number of days back from ``now`` in the given ``timezone``.
    timezone: str
        IANA timezone name (e.g. ``"America/New_York"``, ``"UTC"``).
    """

    tz = timezone(timedelta(hours=0))  # default UTC; in production use pytz/zoneinfo
    if timezone != "UTC":
        # Simple fixed-offset parsing; full IANA support requires pytz/zoneinfo
        try:
            offset_str = timezone.replace(":", "")
            if len(offset_str) >= 3:
                sign = 1 if offset_str[0] != "-" else -1
                hours = int(offset_str[1:3]) if offset_str[0] != "-" else int(offset_str[2:4])
                minutes = int(offset_str[3:5]) if len(offset_str) > 4 else 0
                tz = timezone(timedelta(hours=sign * hours, minutes=sign * minutes))
        except (ValueError, IndexError):
            tz = timezone.utc

    now_local = datetime.now(tz)
    period_start = now_local - timedelta(days=period_days)
    period_end = now_local

    # Contacts created in period
    contacts_created = int(
        await session.scalar(
            select(func.count()).select_from(Contact).where(
                Contact.tenant_id == tenant_id,
                Contact.created_at >= period_start,
                Contact.created_at < period_end,
            )
        )
        or 0
    )

    # Contacts with status ACTIVE (NEW or SUBSCRIBED) in period
    contacts_activated = int(
        await session.scalar(
            select(func.count())
            .select_from(Contact)
            .where(
                Contact.tenant_id == tenant_id,
                Contact.status.in_({"new", "subscribed"}),  # type: ignore[arg-type]
                Contact.created_at >= period_start,
                Contact.created_at < period_end,
            )
        )
        or 0
    )

    # Campaigns launched in period (status -> launched)
    campaigns_launched = int(
        await session.scalar(
            select(func.count()).select_from(Campaign).where(
                Campaign.tenant_id == tenant_id,
                Campaign.status == CampaignStatus.ACTIVE,
                Campaign.created_at >= period_start,
                Campaign.created_at < period_end,
            )
        )
        or 0
    )

    # Messages sent in period
    messages_sent = int(
        await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.tenant_id == tenant_id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.status == MessageStatus.SENT,
                Message.sent_at >= period_start,
                Message.sent_at < period_end,
            )
        )
        or 0
    )

    # Replies received in period
    replies_received = int(
        await session.scalar(
            select(func.count())
            .select_from(Reply)
            .where(
                Reply.tenant_id == tenant_id,
                Reply.created_at >= period_start,
                Reply.created_at < period_end,
            )
        )
        or 0
    )

    # Opportunities created in period
    opportunities_created = int(
        await session.scalar(
            select(func.count()).select_from(Opportunity).where(
                Opportunity.tenant_id == tenant_id,
                Opportunity.created_at >= period_start,
                Opportunity.created_at < period_end,
            )
        )
        or 0
    )

    return ReportsSummary(
        period_start=period_start,
        period_end=period_end,
        timezone=timezone,
        contacts_created=contacts_created,
        contacts_activated=contacts_activated,
        campaigns_launched=campaigns_launched,
        messages_sent=messages_sent,
        replies_received=replies_received,
        opportunities_created=opportunities_created,
    )