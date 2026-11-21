from __future__ import annotations

from typing import Any

import stripe

from reyvo.core.config import get_settings
from reyvo.core.exceptions import ServiceUnavailableError


def _configure() -> None:
    settings = get_settings()
    if not settings.stripe_secret_key:
        raise ServiceUnavailableError("Billing is not configured. Set STRIPE_SECRET_KEY.")
    stripe.api_key = settings.stripe_secret_key


def create_checkout_session(
    *,
    tenant_id: str,
    customer_email: str,
    plan_code: str,
    price_id: str,
    success_url: str,
    cancel_url: str,
) -> dict[str, str]:
    _configure()
    if not price_id:
        raise ServiceUnavailableError(f"Plan '{plan_code}' has no configured Stripe price.")
    session = stripe.checkout.Session.create(
        mode="subscription",
        customer_email=customer_email,
        line_items=[{"price": price_id, "quantity": 1}],
        success_url=success_url,
        cancel_url=cancel_url,
        client_reference_id=tenant_id,
        metadata={"tenant_id": tenant_id, "plan_code": plan_code},
        subscription_data={"metadata": {"tenant_id": tenant_id, "plan_code": plan_code}},
    )
    if not session.url:
        raise ServiceUnavailableError("The billing provider did not return a checkout URL.")
    return {"checkout_url": session.url, "session_id": session.id}


def change_subscription_plan(*, subscription_id: str, price_id: str) -> dict[str, Any]:
    _configure()
    subscription = stripe.Subscription.retrieve(subscription_id, expand=["items.data"])
    items = subscription.get("items", {}).get("data", [])
    if not items:
        raise ServiceUnavailableError(
            "The billing provider returned a subscription without a plan."
        )
    updated = stripe.Subscription.modify(
        subscription_id,
        items=[{"id": items[0]["id"], "price": price_id}],
        proration_behavior="always_invoice",
        payment_behavior="error_if_incomplete",
    )
    return updated.to_dict_recursive()


def create_portal_session(*, customer_id: str, return_url: str) -> str:
    _configure()
    session = stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=return_url,
    )
    if not session.url:
        raise ServiceUnavailableError("The billing provider did not return a portal URL.")
    return session.url


def list_invoices(
    *, customer_id: str, limit: int, starting_after: str | None = None
) -> dict[str, Any]:
    _configure()
    params: dict[str, Any] = {"customer": customer_id, "limit": limit}
    if starting_after:
        params["starting_after"] = starting_after
    invoices = stripe.Invoice.list(**params)
    return {
        "items": [invoice.to_dict_recursive() for invoice in invoices.data],
        "has_more": bool(invoices.has_more),
    }


def verify_webhook(payload: bytes, signature: str) -> dict[str, Any]:
    settings = get_settings()
    if not settings.stripe_webhook_secret:
        raise ServiceUnavailableError("Stripe webhook signing is not configured.")
    try:
        event = stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    except ValueError as exc:
        raise ServiceUnavailableError("Invalid Stripe webhook payload.") from exc
    except stripe.SignatureVerificationError as exc:
        raise ServiceUnavailableError("Invalid Stripe webhook signature.") from exc
    return dict(event)
