from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from reyvo.db.enums import ContactStatus, SubscriptionStatus, TenantStatus
from reyvo.db.models import CampaignEnrollment, Contact, Plan, Subscription, Tenant
from reyvo.services import billing_service
from reyvo.workers import sender
from sqlalchemy import false, select


async def _tenant_id(client, token_pair, auth_headers) -> uuid.UUID:
    response = await client.get("/api/v1/auth/me", headers=auth_headers(token_pair))
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["tenant"]["id"])


@pytest.mark.asyncio
async def test_failed_payment_grace_period_recovers_on_success(
    client, register_account, auth_headers, app
):
    token_pair = await register_account()
    tenant_id = await _tenant_id(client, token_pair, auth_headers)
    failed_at = 1_800_000_000

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.stripe_customer_id = "cus_billing_test"
        subscription.stripe_subscription_id = "sub_billing_test"
        await session.commit()

        await billing_service.handle_webhook_event(
            session,
            {
                "type": "invoice.payment_failed",
                "created": failed_at,
                "data": {
                    "object": {
                        "customer": "cus_billing_test",
                        "subscription": "sub_billing_test",
                    }
                },
            },
        )
        await session.refresh(subscription)
        stored_grace_end = subscription.grace_period_ends_at
        grace_end = stored_grace_end
        if grace_end.tzinfo is None:
            grace_end = grace_end.replace(tzinfo=UTC)
        assert subscription.status == SubscriptionStatus.PAST_DUE
        assert grace_end == datetime.fromtimestamp(failed_at, tz=UTC) + timedelta(days=7)
        tenant = await session.get(Tenant, tenant_id)
        assert tenant.status == TenantStatus.PAST_DUE

        await billing_service.handle_webhook_event(
            session,
            {
                "type": "invoice.payment_failed",
                "created": failed_at + 86_400,
                "data": {
                    "object": {
                        "customer": "cus_billing_test",
                        "subscription": "sub_billing_test",
                    }
                },
            },
        )
        await session.refresh(subscription)
        assert subscription.grace_period_ends_at == stored_grace_end

        await billing_service.handle_webhook_event(
            session,
            {
                "type": "invoice.payment_succeeded",
                "created": failed_at + 172_800,
                "data": {
                    "object": {
                        "customer": "cus_billing_test",
                        "subscription": "sub_billing_test",
                    }
                },
            },
        )
        await session.refresh(subscription)
        assert subscription.status == SubscriptionStatus.ACTIVE
        assert subscription.grace_period_ends_at is None
        tenant = await session.get(Tenant, tenant_id)
        assert tenant.status == TenantStatus.ACTIVE


@pytest.mark.asyncio
async def test_sender_only_selects_past_due_tenant_before_grace_deadline(
    register_account, client, auth_headers, app, monkeypatch
):
    token_pair = await register_account()
    tenant_id = await _tenant_id(client, token_pair, auth_headers)
    eligible_tenants = []

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.status = SubscriptionStatus.PAST_DUE
        subscription.grace_period_ends_at = datetime.now(UTC) - timedelta(seconds=1)
        tenant = await session.get(Tenant, tenant_id)
        tenant.status = TenantStatus.PAST_DUE
        await session.commit()

    monkeypatch.setattr(
        sender, "get_settings", lambda: SimpleNamespace(outbound_sending_enabled=True)
    )
    monkeypatch.setattr(
        sender,
        "_due_query",
        lambda candidate_tenant_id, _limit: (
            eligible_tenants.append(candidate_tenant_id)
            or select(CampaignEnrollment).where(false())
        ),
    )

    assert await sender.run_once(session_factory=app.state.session_factory) == 0
    assert eligible_tenants == []

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.grace_period_ends_at = datetime.now(UTC) + timedelta(days=1)
        await session.commit()

    assert await sender.run_once(session_factory=app.state.session_factory) == 0
    assert eligible_tenants == [tenant_id]


@pytest.mark.asyncio
async def test_downgrade_over_target_limit_is_blocked_before_stripe(
    client, register_account, auth_headers, app, monkeypatch
):
    token_pair = await register_account()
    tenant_id = await _tenant_id(client, token_pair, auth_headers)

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.plan_code = "growth"
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.stripe_subscription_id = "sub_billing_test"
        target = await session.scalar(select(Plan).where(Plan.code == "starter"))
        target.stripe_price_id = "price_starter_test"
        target.limits = {**target.limits, "contacts": 0}
        session.add(
            Contact(
                tenant_id=tenant_id,
                first_name="Test",
                last_name="Contact",
                full_name="Test Contact",
                email="test-contact@example.com",
                email_normalized="test-contact@example.com",
                status=ContactStatus.NEW,
            )
        )
        await session.commit()

    def fail_if_called(**_kwargs):
        pytest.fail("Stripe must not receive a blocked plan change.")

    monkeypatch.setattr(billing_service.stripe_gateway, "change_subscription_plan", fail_if_called)
    response = await client.post(
        "/api/v1/billing/plan-change",
        headers=auth_headers(token_pair),
        json={"plan_code": "starter"},
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "downgrade_blocked"
    assert error["details"]["blockers"] == [
        {"resource": "contacts", "used": 1, "limit": 0}
    ]


@pytest.mark.asyncio
async def test_past_due_subscription_cannot_start_duplicate_checkout(
    client, register_account, auth_headers, app
):
    token_pair = await register_account()
    tenant_id = await _tenant_id(client, token_pair, auth_headers)

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.status = SubscriptionStatus.PAST_DUE
        subscription.stripe_subscription_id = "sub_billing_test"
        await session.commit()

    response = await client.post(
        "/api/v1/billing/checkout",
        headers=auth_headers(token_pair),
        json={"plan_code": "starter"},
    )

    assert response.status_code == 400, response.text
    assert "customer portal" in response.json()["error"]["message"]


@pytest.mark.asyncio
async def test_invoices_are_returned_from_provider_for_workspace_customer(
    client, register_account, auth_headers, app, monkeypatch
):
    token_pair = await register_account()
    tenant_id = await _tenant_id(client, token_pair, auth_headers)

    async with app.state.session_factory() as session:
        subscription = await session.scalar(
            select(Subscription).where(Subscription.tenant_id == tenant_id)
        )
        subscription.stripe_customer_id = "cus_billing_test"
        await session.commit()

    captured = {}

    def fake_list_invoices(*, customer_id, limit, starting_after):
        captured.update(
            customer_id=customer_id,
            limit=limit,
            starting_after=starting_after,
        )
        return {
            "items": [
                {
                    "id": "in_test_123",
                    "number": "INV-123",
                    "status": "paid",
                    "amount_due": 1200,
                    "amount_paid": 1200,
                    "currency": "usd",
                    "created": 1_800_000_000,
                    "due_date": None,
                    "hosted_invoice_url": "https://billing.example/invoice",
                    "invoice_pdf": "https://billing.example/invoice.pdf",
                }
            ],
            "has_more": True,
        }

    monkeypatch.setattr(billing_service.stripe_gateway, "list_invoices", fake_list_invoices)
    response = await client.get(
        "/api/v1/billing/invoices?limit=3&starting_after=in_previous",
        headers=auth_headers(token_pair),
    )

    assert response.status_code == 200, response.text
    assert captured == {
        "customer_id": "cus_billing_test",
        "limit": 3,
        "starting_after": "in_previous",
    }
    assert response.json() == {
        "items": [
            {
                "id": "in_test_123",
                "number": "INV-123",
                "status": "paid",
                "amount_due": 1200,
                "amount_paid": 1200,
                "currency": "USD",
                "created_at": "2027-01-15T08:00:00Z",
                "due_at": None,
                "hosted_invoice_url": "https://billing.example/invoice",
                "invoice_pdf": "https://billing.example/invoice.pdf",
            }
        ],
        "has_more": True,
        "next_cursor": "in_test_123",
    }
