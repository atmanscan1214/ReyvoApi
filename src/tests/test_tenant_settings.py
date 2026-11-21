from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from reyvo.core.utils import utcnow
from reyvo.db.models import ChatConversation, Tenant, User
from reyvo.workers import jobs, sender
from sqlalchemy import select


@pytest.mark.asyncio
async def test_workspace_settings_update_merges_and_returns_defaults(
    client, register_account, auth_headers, app
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    tenant_id = uuid.UUID(tokens["tenant"]["id"])

    async with app.state.session_factory() as session:
        tenant = await session.scalar(select(Tenant).where(Tenant.id == tenant_id))
        tenant.settings = {"keep_existing": True}
        await session.commit()

    response = await client.patch(
        "/api/v1/tenants/current",
        headers=headers,
        json={
            "name": "Northstar Agency",
            "timezone": "America/Chicago",
            "physical_address": {
                "line1": "1 Main Street",
                "city": "Austin",
                "postal": "78701",
                "country": "US",
            },
            "settings": {
                "default_sending_window": {
                    "local_window": {"start": 8, "end": 18},
                    "send_days": ["mon", "tue", "wed", "thu", "fri"],
                },
                "default_daily_cap": 150,
                "default_signature": "Northstar Agency",
                "chat_retention_days": 180,
                "ai_drafting_enabled": False,
            },
        },
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["name"] == "Northstar Agency"
    assert result["timezone"] == "America/Chicago"
    assert result["physical_address"]["line1"] == "1 Main Street"
    assert result["settings"]["keep_existing"] is True
    assert result["settings"]["default_daily_cap"] == 150
    assert result["settings"]["chat_retention_days"] == 180
    assert result["settings"]["ai_drafting_enabled"] is False

    contact = await client.post(
        "/api/v1/contacts",
        headers=headers,
        json={"email": "settings-default@target.com", "first_name": "Sam"},
    )
    campaign = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Workspace default test",
            "contact_ids": [contact.json()["id"]],
            "steps": [
                {
                    "step_order": 1,
                    "subject_template": "Hello",
                    "body_html_template": "<p>Hello</p>",
                }
            ],
        },
    )
    assert campaign.status_code == 201, campaign.text
    campaign_data = campaign.json()
    assert campaign_data["timezone"] == "America/Chicago"
    assert campaign_data["daily_cap"] == 150
    assert campaign_data["sending_window"]["local_window"] == {"start": 8, "end": 18}
    assert campaign_data["sending_window"]["send_days"] == ["mon", "tue", "wed", "thu", "fri"]


def test_sender_enforces_workspace_window_shape_and_signature():
    campaign = SimpleNamespace(
        timezone="UTC",
        sending_window={
            "local_window": {"start": 9, "end": 17},
            "send_days": ["mon", "tue", "wed", "thu", "fri"],
        },
    )
    monday_at_ten = datetime(2026, 1, 5, 10, tzinfo=UTC)
    monday_before_start = datetime(2026, 1, 5, 8, tzinfo=UTC)
    saturday_at_ten = datetime(2026, 1, 10, 10, tzinfo=UTC)

    assert sender._within_sending_window(campaign, monday_at_ten)
    assert not sender._within_sending_window(campaign, monday_before_start)
    assert not sender._within_sending_window(campaign, saturday_at_ten)

    tenant = SimpleNamespace(settings={"default_signature": "<script>alert(1)</script>"})
    account = SimpleNamespace(signature_html=None)
    signature_html, signature_text = sender._workspace_signature(tenant, account)
    assert signature_html == "<br><br>&lt;script&gt;alert(1)&lt;/script&gt;"
    assert signature_text == "\n\n<script>alert(1)</script>"


@pytest.mark.asyncio
async def test_chat_retention_uses_workspace_setting(
    app, register_account, monkeypatch
):
    short_retention = await register_account(email="short-retention@example.com")
    long_retention = await register_account(email="long-retention@example.com")
    tenant_ids = [
        uuid.UUID(short_retention["tenant"]["id"]),
        uuid.UUID(long_retention["tenant"]["id"]),
    ]
    old_activity = utcnow() - timedelta(days=40)

    async with app.state.session_factory() as session:
        short_tenant = await session.get(Tenant, tenant_ids[0])
        long_tenant = await session.get(Tenant, tenant_ids[1])
        short_tenant.settings = {"chat_retention_days": 30}
        long_tenant.settings = {"chat_retention_days": 180}
        users = (
            await session.scalars(
                select(User).where(
                    User.email.in_(
                        ["short-retention@example.com", "long-retention@example.com"]
                    )
                )
            )
        ).all()
        users_by_email = {user.email: user.id for user in users}
        session.add_all(
            [
                ChatConversation(
                    tenant_id=tenant_ids[0],
                    user_id=users_by_email["short-retention@example.com"],
                    title="Old short-retention chat",
                    updated_at=old_activity,
                ),
                ChatConversation(
                    tenant_id=tenant_ids[1],
                    user_id=users_by_email["long-retention@example.com"],
                    title="Old long-retention chat",
                    updated_at=old_activity,
                ),
            ]
        )
        await session.commit()

    monkeypatch.setattr(
        jobs, "get_settings", lambda: SimpleNamespace(chat_retention_days=90)
    )
    deleted = await jobs.cleanup_chat_history(
        {"session_factory": app.state.session_factory}
    )

    assert deleted == 1
    async with app.state.session_factory() as session:
        remaining = list((await session.scalars(select(ChatConversation))).all())
        assert len(remaining) == 1
        assert remaining[0].tenant_id == tenant_ids[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "field"),
    [
        ({"timezone": "Not/A_Timezone"}, "timezone"),
        ({"settings": {"default_daily_cap": 0}}, "settings"),
        (
            {
                "settings": {
                    "default_sending_window": {
                        "local_window": {"start": 19, "end": 8},
                        "send_days": ["mon"],
                    }
                }
            },
            "settings",
        ),
    ],
)
async def test_workspace_settings_reject_invalid_values(
    client, register_account, auth_headers, payload, field
):
    tokens = await register_account()
    response = await client.patch(
        "/api/v1/tenants/current",
        headers=auth_headers(tokens),
        json=payload,
    )

    assert response.status_code == 422, response.text
    assert field in response.text
