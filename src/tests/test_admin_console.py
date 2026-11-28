from __future__ import annotations

import uuid

from reyvo.db.models import User
from sqlalchemy import select


async def _make_platform_admin(app, email: str) -> None:
    session_factory = app.state.session_factory
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        user.is_platform_admin = True
        await session.commit()


async def test_platform_console_covers_tenant_lifecycle_and_support_access(
    client, register_account, auth_headers, app
):
    customer = await register_account()
    customer_headers = auth_headers(customer)
    tenant_id = customer["tenant"]["id"]

    staff = await register_account(
        email="staff@reyvo.example", agency_name="Reyvo Platform"
    )
    staff_headers = auth_headers(staff)
    await _make_platform_admin(app, "staff@reyvo.example")
    await _make_platform_admin(app, "owner@example.com")

    # Search by owner email finds the tenant.
    listing = await client.get(
        "/api/v1/admin/tenants",
        headers=staff_headers,
        params={"search": "owner@example.com"},
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["total"] == 1
    assert listing.json()["items"][0]["id"] == tenant_id

    profile = await client.get(
        f"/api/v1/admin/tenants/{tenant_id}", headers=staff_headers
    )
    assert profile.status_code == 200, profile.text
    body = profile.json()
    assert body["owner"]["email"] == "owner@example.com"
    assert body["usage"]["seats"] == 1
    assert body["mrr_cents"] == 0
    assert body["abuse"]["risk"] == "low"
    assert body["support_access"] == []

    overview = await client.get("/api/v1/admin/overview", headers=staff_headers)
    assert overview.status_code == 200, overview.text
    summary = overview.json()
    assert summary["tenants_total"] >= 2
    assert summary["tenants_by_status"]["trial"] >= 2
    assert summary["abuse_risk_counts"]["low"] >= 2

    suspended = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/suspend",
        headers=staff_headers,
        json={"suspend": True, "suspension_reason": "Payment review"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["status"] == "suspended"
    assert suspended.json()["suspension_reason"] == "Payment review"

    reactivated = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/suspend",
        headers=staff_headers,
        json={"suspend": False},
    )
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()["status"] == "active"
    assert reactivated.json()["suspension_reason"] is None

    extended = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/trial-extend",
        headers=staff_headers,
        json={},
    )
    assert extended.status_code == 200, extended.text
    assert extended.json()["trial_ends_at"] is not None

    changed = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/plan-change",
        headers=staff_headers,
        json={"plan_code": "growth"},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["plan_code"] == "growth"

    credited = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/apply-credit",
        headers=staff_headers,
        json={"amount_cents": 5_000, "reason": "Goodwill credit"},
    )
    assert credited.status_code == 200, credited.text

    profile = await client.get(
        f"/api/v1/admin/tenants/{tenant_id}", headers=staff_headers
    )
    assert profile.json()["mrr_cents"] == 49_900
    assert profile.json()["credit_balance_cents"] == 5_000

    # Support access requires a reason and is visible to the tenant while active.
    granted = await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/support-access",
        headers=staff_headers,
        json={"reason": "Investigating a delivery failure", "hours": 2},
    )
    assert granted.status_code == 201, granted.text
    grant_id = granted.json()["id"]
    assert granted.json()["revoked_at"] is None

    visible = await client.get(
        "/api/v1/tenants/current/support-access", headers=customer_headers
    )
    assert visible.status_code == 200, visible.text
    assert [item["id"] for item in visible.json()] == [grant_id]
    assert visible.json()[0]["reason"] == "Investigating a delivery failure"

    missing_reason = await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/support-access",
        headers=staff_headers,
        json={"reason": "", "hours": 2},
    )
    assert missing_reason.status_code == 422

    revoked = await client.delete(
        f"/api/v1/admin/support-access/{grant_id}", headers=staff_headers
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["revoked_at"] is not None

    visible = await client.get(
        "/api/v1/tenants/current/support-access", headers=customer_headers
    )
    assert visible.json() == []

    reset = await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/reset-mfa", headers=staff_headers
    )
    assert reset.status_code == 200, reset.text
    assert "MFA reset" in reset.json()["detail"]

    logged_out = await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/force-logout", headers=staff_headers
    )
    assert logged_out.status_code == 200, logged_out.text
    assert "revoked" in logged_out.json()["detail"]

    # The customer's session is gone.
    assert (
        await client.get("/api/v1/auth/me", headers=customer_headers)
    ).status_code == 401

    deleted = await client.delete(
        f"/api/v1/admin/tenants/{tenant_id}", headers=staff_headers
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["status"] == "deleted"


async def test_platform_admin_can_reactivate_own_suspended_tenant(
    client, register_account, auth_headers, app
):
    """Suspending the admin's own tenant must not lock staff out of the console."""
    account = await register_account(email="self-admin@example.com")
    headers = auth_headers(account)
    tenant_id = account["tenant"]["id"]
    await _make_platform_admin(app, "self-admin@example.com")

    suspended = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/suspend",
        headers=headers,
        json={"suspend": True, "suspension_reason": "Abuse investigation"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["status"] == "suspended"

    # The platform admin keeps access while their own workspace is suspended.
    profile = await client.get(f"/api/v1/admin/tenants/{tenant_id}", headers=headers)
    assert profile.status_code == 200, profile.text
    assert profile.json()["suspension_reason"] == "Abuse investigation"

    reactivated = await client.patch(
        f"/api/v1/admin/tenants/{tenant_id}/suspend",
        headers=headers,
        json={"suspend": False},
    )
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()["status"] == "active"
    assert reactivated.json()["suspension_reason"] is None


async def test_platform_console_requires_platform_staff(
    client, register_account, auth_headers
):
    account = await register_account()
    headers = auth_headers(account)

    for method, path in [
        ("get", "/api/v1/admin/tenants"),
        ("get", "/api/v1/admin/overview"),
        ("get", "/api/v1/admin/audit-logs"),
        ("get", "/api/v1/admin/support-access"),
    ]:
        response = await getattr(client, method)(path, headers=headers)
        assert response.status_code == 403, (path, response.text)
        assert response.json()["error"]["code"] == "forbidden"

    tenant_id = uuid.UUID(account["tenant"]["id"])
    granted = await client.post(
        f"/api/v1/admin/tenants/{tenant_id}/support-access",
        headers=headers,
        json={"reason": "Should not be allowed", "hours": 1},
    )
    assert granted.status_code == 403
