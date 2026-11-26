from __future__ import annotations

import csv
import io
import uuid

import pytest
from reyvo.db.enums import SuppressionReason
from reyvo.db.models import Company, Contact, ImportJob, Suppression


def _rows(csv_text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(csv_text)))


@pytest.mark.asyncio
async def test_workspace_export_returns_every_csv_section(
    client, register_account, auth_headers, app
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    tenant_id = uuid.UUID(tokens["tenant"]["id"])

    async with app.state.session_factory() as session:
        session.add_all(
            [
                Company(
                    tenant_id=tenant_id,
                    name="=Northwind",
                    normalized_name="=northwind",
                ),
                Contact(
                    tenant_id=tenant_id,
                    email="ana@northwind.com",
                    email_normalized="ana@northwind.com",
                    first_name="=Ana",
                    last_name="Reyes",
                    full_name="Ana Reyes",
                ),
                ImportJob(
                    tenant_id=tenant_id,
                    filename="contacts.csv",
                    row_count=2,
                    imported_count=1,
                    duplicate_count=1,
                ),
                Suppression(
                    tenant_id=tenant_id,
                    email_normalized="unsub@northwind.com",
                    reason=SuppressionReason.UNSUBSCRIBE,
                ),
            ]
        )
        await session.commit()

    updated = await client.patch(
        "/api/v1/tenants/current", headers=headers, json={"name": "Exported Agency"}
    )
    assert updated.status_code == 200, updated.text

    response = await client.get("/api/v1/tenants/current/export", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload) == {
        "contacts",
        "companies",
        "campaigns",
        "imports",
        "suppressions",
        "audit_logs",
    }

    for section in payload.values():
        assert section.splitlines()[0]

    assert _rows(payload["contacts"])[0]["email"] == "ana@northwind.com"
    assert _rows(payload["contacts"])[0]["first_name"] == "'=Ana"
    # Formula-leading cells are neutralised in the export.
    assert _rows(payload["companies"])[0]["name"] == "'=Northwind"
    assert _rows(payload["imports"])[0]["filename"] == "contacts.csv"
    assert _rows(payload["imports"])[0]["duplicates"] == "1"
    assert _rows(payload["suppressions"])[0]["email"] == "unsub@northwind.com"
    assert "tenant.updated" in payload["audit_logs"]


@pytest.mark.asyncio
async def test_single_owner_can_delete_workspace(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)

    response = await client.delete("/api/v1/tenants/current", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "deleted"

    relogin = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "owner@example.com",
            "password": "correct-horse-battery-staple",
        },
    )
    assert relogin.status_code == 403
    assert "not available" in relogin.json()["error"]["message"].lower()
