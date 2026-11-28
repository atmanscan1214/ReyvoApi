from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.config import get_settings
from reyvo.core.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
)
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    MemberRole,
    MembershipStatus,
    NotificationType,
    SubscriptionStatus,
    TenantStatus,
)
from reyvo.db.models import Contact, EmailAccount, Membership, Plan, Subscription, Tenant
from reyvo.integrations.billing import stripe_gateway
from reyvo.schemas.billing import (
    CheckoutRequest,
    CheckoutResponse,
    InvoicePage,
    InvoiceRead,
)
from reyvo.services import notification_service

BILLING_GRACE_PERIOD = timedelta(days=7)
PLAN_USAGE_FIELDS = {
    "contacts": "contacts",
    "sending_inboxes": "sending_inboxes",
    "daily_send_cap": "daily_send_cap",
    "seats": "seats",
}

DEFAULT_PLANS = [
    {
        "code": "trial",
        "name": "Trial",
        "limits": {"contacts": 250, "sending_inboxes": 1, "daily_send_cap": 50},
    },
    {
        "code": "starter",
        "name": "Starter",
        "limits": {"contacts": 2_500, "sending_inboxes": 2, "daily_send_cap": 100},
    },
    {
        "code": "growth",
        "name": "Growth",
        "limits": {"contacts": 25_000, "sending_inboxes": 8, "daily_send_cap": 500},
    },
    {
        "code": "scale",
        "name": "Scale",
        "limits": {"contacts": 100_000, "sending_inboxes": 25, "daily_send_cap": 2_000},
    },
]


async def ensure_default_plans(session: AsyncSession) -> None:
    settings = get_settings()
    prices = {
        "starter": settings.stripe_price_starter,
        "growth": settings.stripe_price_growth,
        "scale": settings.stripe_price_scale,
    }
    existing = {plan.code: plan for plan in (await session.scalars(select(Plan))).all()}
    if existing:
        changed = False
        for code, price_id in prices.items():
            plan = existing.get(code)
            if plan is not None and plan.stripe_price_id is None and price_id:
                plan.stripe_price_id = price_id
                changed = True
        if changed:
            await session.commit()
        return
    for item in DEFAULT_PLANS:
        session.add(
            Plan(
                code=item["code"],
                name=item["name"],
                limits=item["limits"],
                stripe_price_id=prices.get(item["code"]),
                active=True,
            )
        )
    await session.commit()


async def list_plans(session: AsyncSession) -> list[Plan]:
    stmt = select(Plan).where(Plan.active.is_(True)).order_by(Plan.code)
    plans = list((await session.scalars(stmt)).all())
    if not plans:
        await ensure_default_plans(session)
        plans = list((await session.scalars(stmt)).all())
    return plans


async def get_subscription(session: AsyncSession, tenant_id: uuid.UUID) -> Subscription:
    subscription = await session.scalar(
        select(Subscription).where(Subscription.tenant_id == tenant_id)
    )
    if subscription is None:
        subscription = Subscription(
            tenant_id=tenant_id,
            plan_code="trial",
            status=SubscriptionStatus.TRIALING,
            trial_ends_at=utcnow() + timedelta(days=14),
        )
        session.add(subscription)
        await session.commit()
        await session.refresh(subscription)
    return subscription


async def create_checkout(
    session: AsyncSession, principal: Principal, payload: CheckoutRequest
) -> CheckoutResponse:
    subscription = await get_subscription(session, principal.tenant_id)
    if (
        subscription.stripe_subscription_id
        and subscription.status != SubscriptionStatus.CANCELED
    ):
        raise BadRequestError(
            "An existing subscription is associated with this workspace. "
            "Manage it in the customer portal."
        )
    plan = await session.scalar(
        select(Plan).where(Plan.code == payload.plan_code, Plan.active.is_(True))
    )
    if plan is None:
        raise NotFoundError("The selected plan is not available.")
    if not plan.stripe_price_id:
        raise ServiceUnavailableError(f"Plan '{plan.code}' has no configured Stripe price.")
    settings = get_settings()
    base_url = settings.app_public_url.rstrip("/")
    success_url = payload.success_url or f"{base_url}/billing?checkout=success"
    cancel_url = payload.cancel_url or f"{base_url}/billing?checkout=cancelled"

    result = stripe_gateway.create_checkout_session(
        tenant_id=str(principal.tenant_id),
        customer_email=principal.user.email,
        plan_code=payload.plan_code,
        price_id=plan.stripe_price_id,
        success_url=success_url,
        cancel_url=cancel_url,
    )
    return CheckoutResponse(checkout_url=result["checkout_url"], session_id=result["session_id"])


async def _tenant_usage(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, int]:
    async def count(model, *conditions) -> int:
        stmt = (
            select(func.count())
            .select_from(model)
            .where(model.tenant_id == tenant_id, *conditions)
        )
        return int(await session.scalar(stmt) or 0)

    return {
        "contacts": await count(Contact),
        "sending_inboxes": await count(EmailAccount),
        "daily_send_cap": int(
            await session.scalar(
                select(func.coalesce(func.sum(EmailAccount.daily_cap), 0)).where(
                    EmailAccount.tenant_id == tenant_id
                )
            )
            or 0
        ),
        "seats": await count(Membership, Membership.status == MembershipStatus.ACTIVE),
    }


async def change_plan(
    session: AsyncSession, principal: Principal, plan_code: str
) -> Subscription:
    target = await session.scalar(
        select(Plan).where(Plan.code == plan_code, Plan.active.is_(True))
    )
    if target is None:
        raise NotFoundError("The selected plan is not available.")
    if not target.stripe_price_id:
        raise ServiceUnavailableError(f"Plan '{target.code}' has no configured Stripe price.")

    subscription = await get_subscription(session, principal.tenant_id)
    if subscription.plan_code == target.code:
        raise BadRequestError("This workspace is already on that plan.")
    if subscription.status != SubscriptionStatus.ACTIVE:
        raise BadRequestError("Plan changes require an active subscription.")
    if not subscription.stripe_subscription_id:
        raise BadRequestError("A paid subscription is required to change plans.")

    current = await session.scalar(select(Plan).where(Plan.code == subscription.plan_code))
    usage = await _tenant_usage(session, principal.tenant_id)
    blockers = [
        {"resource": field, "used": usage[field], "limit": int(limit)}
        for field in PLAN_USAGE_FIELDS
        if (limit := target.limits.get(field)) is not None and usage[field] > int(limit)
    ]
    if blockers:
        is_downgrade = current is not None and any(
            (target_limit := target.limits.get(field)) is not None
            and (current_limit := current.limits.get(field)) is not None
            and int(target_limit) < int(current_limit)
            for field in PLAN_USAGE_FIELDS
        )
        raise ConflictError(
            (
                "Reduce workspace usage below the selected plan's limits before downgrading."
                if is_downgrade
                else "The selected plan's limits are below current workspace usage."
            ),
            code="downgrade_blocked" if is_downgrade else "plan_limit_exceeded",
            details={"blockers": blockers},
        )

    stripe_gateway.change_subscription_plan(
        subscription_id=subscription.stripe_subscription_id,
        price_id=target.stripe_price_id,
    )
    subscription.plan_code = target.code
    tenant = await session.get(Tenant, principal.tenant_id)
    if tenant is not None:
        tenant.plan_code = target.code
    await session.commit()
    await session.refresh(subscription)
    return subscription


def _from_unix_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(int(value), tz=UTC)


def _invoice_read(raw: dict[str, Any]) -> InvoiceRead:
    return InvoiceRead(
        id=str(raw.get("id") or ""),
        number=raw.get("number"),
        status=raw.get("status"),
        amount_due=int(raw.get("amount_due") or 0),
        amount_paid=int(raw.get("amount_paid") or 0),
        currency=str(raw.get("currency") or "usd").upper(),
        created_at=_from_unix_timestamp(raw.get("created")),
        due_at=_from_unix_timestamp(raw.get("due_date")),
        hosted_invoice_url=raw.get("hosted_invoice_url"),
        invoice_pdf=raw.get("invoice_pdf"),
    )


async def list_invoices(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    *,
    limit: int,
    starting_after: str | None,
) -> InvoicePage:
    subscription = await get_subscription(session, tenant_id)
    if not subscription.stripe_customer_id:
        return InvoicePage(items=[], has_more=False, next_cursor=None)

    page = stripe_gateway.list_invoices(
        customer_id=subscription.stripe_customer_id,
        limit=limit,
        starting_after=starting_after,
    )
    items = [_invoice_read(invoice) for invoice in page["items"]]
    return InvoicePage(
        items=items,
        has_more=page["has_more"],
        next_cursor=items[-1].id if page["has_more"] and items else None,
    )


async def create_portal(
    session: AsyncSession, principal: Principal, *, return_url: str | None = None
) -> str:
    settings = get_settings()
    subscription = await get_subscription(session, principal.tenant_id)
    if not subscription.stripe_customer_id:
        raise BadRequestError("This workspace does not have a billing account yet.")
    url = stripe_gateway.create_portal_session(
        customer_id=subscription.stripe_customer_id,
        return_url=return_url or f"{settings.app_public_url.rstrip('/')}/billing",
    )
    return url


async def handle_webhook_event(session: AsyncSession, event: dict[str, Any]) -> None:
    event_type = event.get("type", "")
    data = (event.get("data") or {}).get("object") or {}

    if event_type == "checkout.session.completed":
        metadata = data.get("metadata") or {}
        tenant_id = metadata.get("tenant_id") or data.get("client_reference_id")
        if not tenant_id:
            return
        subscription = await get_subscription(session, uuid.UUID(str(tenant_id)))
        subscription.stripe_customer_id = data.get("customer") or subscription.stripe_customer_id
        subscription.stripe_subscription_id = (
            data.get("subscription") or subscription.stripe_subscription_id
        )
        plan_code = metadata.get("plan_code")
        if plan_code:
            plan = await session.scalar(select(Plan).where(Plan.code == plan_code))
            if plan is None:
                raise NotFoundError("The checkout references an unknown plan.")
            subscription.plan_code = plan.code
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.grace_period_ends_at = None
        tenant = await session.get(Tenant, subscription.tenant_id)
        if tenant is not None:
            tenant.plan_code = subscription.plan_code
            tenant.status = TenantStatus.ACTIVE
            tenant.clear_canceled_fields()
        await session.commit()
        return

    if event_type not in {
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "invoice.payment_failed",
        "invoice.payment_succeeded",
        "invoice.paid",
    }:
        return

    parent = (data.get("parent") or {}).get("subscription_details") or {}
    stripe_subscription_id = (
        data.get("subscription")
        or parent.get("subscription")
        or (data.get("id") if event_type.startswith("customer.subscription.") else None)
    )
    customer_id = data.get("customer")
    subscription = None
    if stripe_subscription_id:
        subscription = await session.scalar(
            select(Subscription).where(
                Subscription.stripe_subscription_id == stripe_subscription_id
            )
        )
    if subscription is None and customer_id:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.stripe_customer_id == customer_id)
        )
    if subscription is None:
        return

    billing_issue: str | None = None
    if event_type == "customer.subscription.deleted":
        subscription.status = SubscriptionStatus.CANCELED
        subscription.grace_period_ends_at = None
        billing_issue = "The subscription was canceled."
    elif event_type in {"invoice.payment_succeeded", "invoice.paid"}:
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.grace_period_ends_at = None
    elif event_type == "invoice.payment_failed":
        subscription.status = SubscriptionStatus.PAST_DUE
        if subscription.grace_period_ends_at is None:
            failed_at = _from_unix_timestamp(event.get("created")) or utcnow()
            subscription.grace_period_ends_at = failed_at + BILLING_GRACE_PERIOD
        billing_issue = "A payment failed and the subscription is past due."
    else:
        raw_status = data.get("status")
        if raw_status == "incomplete_expired":
            subscription.status = SubscriptionStatus.CANCELED
        elif raw_status in {status.value for status in SubscriptionStatus}:
            subscription.status = SubscriptionStatus(raw_status)
        if subscription.status == SubscriptionStatus.PAST_DUE:
            if subscription.grace_period_ends_at is None:
                failed_at = _from_unix_timestamp(event.get("created")) or utcnow()
                subscription.grace_period_ends_at = failed_at + BILLING_GRACE_PERIOD
                billing_issue = "A payment failed and the subscription is past due."
        else:
            subscription.grace_period_ends_at = None
        if data.get("current_period_start"):
            subscription.current_period_start = _from_unix_timestamp(
                data["current_period_start"]
            )
        if data.get("current_period_end"):
            subscription.current_period_end = _from_unix_timestamp(data["current_period_end"])
        subscription.cancel_at_period_end = bool(data.get("cancel_at_period_end"))
        items = (data.get("items") or {}).get("data") or []
        if items:
            price = items[0].get("price")
            price_id = price.get("id") if isinstance(price, dict) else price
            if price_id:
                plan_code = await session.scalar(
                    select(Plan.code).where(Plan.stripe_price_id == price_id)
                )
                if plan_code:
                    subscription.plan_code = plan_code

    subscription.stripe_customer_id = customer_id or subscription.stripe_customer_id
    if stripe_subscription_id and event_type.startswith("customer.subscription."):
        subscription.stripe_subscription_id = stripe_subscription_id
    tenant = await session.get(Tenant, subscription.tenant_id)
    if tenant is not None:
        if subscription.status == SubscriptionStatus.PAST_DUE:
            tenant.status = TenantStatus.PAST_DUE
        elif subscription.status == SubscriptionStatus.CANCELED:
            tenant.status = TenantStatus.CANCELED
            if tenant.canceled_at is None:
                tenant.canceled_at = utcnow()
                tenant.cancellation_reason = f"Subscription {subscription.status.value} via Stripe"
        elif subscription.status == SubscriptionStatus.UNPAID:
            tenant.status = TenantStatus.PAST_DUE
        elif subscription.status in {
            SubscriptionStatus.ACTIVE,
            SubscriptionStatus.TRIALING,
        }:
            tenant.status = (
                TenantStatus.TRIAL
                if subscription.status == SubscriptionStatus.TRIALING
                else TenantStatus.ACTIVE
            )
            if tenant.status == TenantStatus.ACTIVE:
                tenant.clear_canceled_fields()
        tenant.plan_code = subscription.plan_code
    if billing_issue is not None:
        await notification_service.notify(
            session,
            tenant_id=subscription.tenant_id,
            type=NotificationType.BILLING_ISSUE,
            title="Billing issue",
            summary=billing_issue,
            link="/app/billing",
            roles={MemberRole.OWNER, MemberRole.ADMIN},
            dedupe=timedelta(hours=24),
        )
    await session.commit()


async def get_tenant_for_subscription(session: AsyncSession, subscription: Subscription) -> Tenant:
    tenant = await session.get(Tenant, subscription.tenant_id)
    if tenant is None:
        raise NotFoundError("Tenant not found.")
    return tenant
