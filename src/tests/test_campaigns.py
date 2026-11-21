from __future__ import annotations


async def _create_campaign(
    client, headers, contact_ids, email_account_ids=None, *, with_address=True
):
    if with_address:
        await _set_workspace_address(client, headers)
    return await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Nursing leaders Q1",
            "audience_type": "contacts",
            "contact_ids": contact_ids,
            "email_account_ids": email_account_ids or [],
            "daily_cap": 50,
            "steps": [
                {
                    "step_order": 1,
                    "delay_business_days": 0,
                    "subject_template": "Quick question for {{first_name}}",
                    "body_html_template": (
                        "<p>Hi {{first_name}}, can we talk about {{company}}?</p>"
                    ),
                    "body_text_template": "Hi {{first_name}}, can we talk about {{company}}?",
                }
            ],
        },
    )


async def _set_workspace_address(client, headers):
    response = await client.patch(
        "/api/v1/tenants/current",
        headers=headers,
        json={
            "physical_address": {
                "line1": "1 Main Street",
                "city": "Austin",
                "postal": "78701",
                "country": "US",
            }
        },
    )
    assert response.status_code == 200, response.text


async def _post(client, headers, campaign_id, action):
    return await client.post(f"/api/v1/campaigns/{campaign_id}/{action}", headers=headers)


async def test_campaign_lifecycle(client, register_account, auth_headers, seed_email_account):
    tokens = await register_account()
    headers = auth_headers(tokens)
    tenant_id = tokens["tenant"]["id"]
    account_id = await seed_email_account(tenant_id)

    contact = await client.post(
        "/api/v1/contacts",
        headers=headers,
        json={"email": "lead@target.com", "first_name": "Lee", "last_name": "Lead"},
    )
    contact_id = contact.json()["id"]

    created = await _create_campaign(client, headers, [contact_id], [str(account_id)])
    assert created.status_code == 201, created.text
    campaign = created.json()
    assert campaign["status"] == "draft"
    assert len(campaign["steps"]) == 1

    preview = await client.post(
        f"/api/v1/campaigns/{campaign['id']}/preview",
        headers=headers,
        json={"contact_id": contact_id, "step_order": 1},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["subject"] == "Quick question for Lee"

    preflight = await client.get(f"/api/v1/campaigns/{campaign['id']}/preflight", headers=headers)
    assert preflight.status_code == 200
    assert preflight.json()["ok"] is False
    assert any("approved" in message for message in preflight.json()["errors"])
    assert preflight.json()["sendable"] == 1

    submitted = await client.post(f"/api/v1/campaigns/{campaign['id']}/submit", headers=headers)
    assert submitted.status_code == 200
    assert submitted.json()["status"] == "pending_approval"

    approved = await client.post(f"/api/v1/campaigns/{campaign['id']}/approve", headers=headers)
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    preflight = await client.get(f"/api/v1/campaigns/{campaign['id']}/preflight", headers=headers)
    assert preflight.status_code == 200
    assert preflight.json()["ok"] is True

    launched = await client.post(f"/api/v1/campaigns/{campaign['id']}/launch", headers=headers)
    assert launched.status_code == 200, launched.text
    assert launched.json()["status"] == "active"

    stats = await client.get(f"/api/v1/campaigns/{campaign['id']}/stats", headers=headers)
    assert stats.status_code == 200
    assert stats.json()["enrolled"] == 1
    assert stats.json()["active"] == 1

    paused = await client.post(f"/api/v1/campaigns/{campaign['id']}/pause", headers=headers)
    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"

    resumed = await client.post(f"/api/v1/campaigns/{campaign['id']}/resume", headers=headers)
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "active"


async def test_campaign_launch_is_blocked_without_workspace_physical_address(
    client, register_account, auth_headers
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    contact = await client.post(
        "/api/v1/contacts",
        headers=headers,
        json={"email": "address-check@target.com", "first_name": "Ari"},
    )
    campaign = await _create_campaign(
        client, headers, [contact.json()["id"]], with_address=False
    )
    campaign_id = campaign.json()["id"]

    submitted = await client.post(f"/api/v1/campaigns/{campaign_id}/submit", headers=headers)
    assert submitted.status_code == 200, submitted.text
    approved = await client.post(f"/api/v1/campaigns/{campaign_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text

    preflight = await client.get(
        f"/api/v1/campaigns/{campaign_id}/preflight", headers=headers
    )
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["ok"] is False
    assert any("physical address" in error for error in preflight.json()["errors"])

    launch = await client.post(f"/api/v1/campaigns/{campaign_id}/launch", headers=headers)
    assert launch.status_code != 200
    assert "physical address" in launch.text.lower()


async def test_campaign_cannot_resume_after_step_update_invalidates_approval(
    client, register_account, auth_headers, seed_email_account
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    tenant_id = tokens["tenant"]["id"]
    account_id = await seed_email_account(tenant_id)

    contact = await client.post(
        "/api/v1/contacts",
        headers=headers,
        json={"email": "lead@target.com", "first_name": "Lee"},
    )
    campaign = await _create_campaign(client, headers, [contact.json()["id"]], [str(account_id)])
    campaign_id = campaign.json()["id"]

    submitted = await client.post(f"/api/v1/campaigns/{campaign_id}/submit", headers=headers)
    assert submitted.status_code == 200
    approved = await client.post(f"/api/v1/campaigns/{campaign_id}/approve", headers=headers)
    assert approved.status_code == 200
    launched = await client.post(f"/api/v1/campaigns/{campaign_id}/launch", headers=headers)
    assert launched.status_code == 200, launched.text
    paused = await client.post(f"/api/v1/campaigns/{campaign_id}/pause", headers=headers)
    assert paused.status_code == 200

    updated = await client.patch(
        f"/api/v1/campaigns/{campaign_id}",
        headers=headers,
        json={
            "steps": [
                {
                    "step_order": 1,
                    "delay_business_days": 0,
                    "subject_template": "Changed after approval",
                    "body_html_template": "<p>Changed after approval</p>",
                }
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["approval_status"] == "pending"

    resumed = await client.post(f"/api/v1/campaigns/{campaign_id}/resume", headers=headers)
    assert resumed.status_code == 400


async def test_launch_preflight_blocks_suppressed_audience(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)

    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "blocked@target.com"}
    )
    contact_id = contact.json()["id"]

    campaign = await _create_campaign(client, headers, [contact_id])
    assert campaign.status_code == 201

    await client.post("/api/v1/suppressions", headers=headers, json={"email": "blocked@target.com"})

    preflight = await client.get(
        f"/api/v1/campaigns/{campaign.json()['id']}/preflight", headers=headers
    )
    assert preflight.status_code == 200
    assert preflight.json()["ok"] is False
    assert any("suppressed" in message for message in preflight.json()["errors"])


async def test_campaign_cannot_launch_before_approval(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "lead@target.com"}
    )
    campaign = await _create_campaign(client, headers, [contact.json()["id"]])

    response = await client.post(
        f"/api/v1/campaigns/{campaign.json()['id']}/launch", headers=headers
    )
    assert response.status_code == 400


async def test_campaign_step_update_replaces_steps(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "lead@target.com"}
    )
    campaign = await _create_campaign(client, headers, [contact.json()["id"]])

    updated = await client.patch(
        f"/api/v1/campaigns/{campaign.json()['id']}",
        headers=headers,
        json={
            "steps": [
                {
                    "step_order": 1,
                    "delay_business_days": 0,
                    "subject_template": "Updated subject for {{first_name}}",
                    "body_html_template": "<p>Updated</p>",
                }
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["steps"][0]["subject_template"] == ("Updated subject for {{first_name}}")
    assert updated.json()["approval_status"] == "pending"


async def test_step_approval_restores_paused_campaign_after_step_update(
    client, register_account, auth_headers, seed_email_account
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    account_id = await seed_email_account(tokens["tenant"]["id"])
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "step@target.com", "first_name": "Sam"}
    )
    campaign = await _create_campaign(
        client, headers, [contact.json()["id"]], [str(account_id)]
    )
    campaign_id = campaign.json()["id"]

    assert (await _post(client, headers, campaign_id, "submit")).status_code == 200
    assert (await _post(client, headers, campaign_id, "approve")).status_code == 200
    launched = await client.post(f"/api/v1/campaigns/{campaign_id}/launch", headers=headers)
    assert launched.status_code == 200, launched.text
    assert (await _post(client, headers, campaign_id, "pause")).status_code == 200

    updated = await client.patch(
        f"/api/v1/campaigns/{campaign_id}",
        headers=headers,
        json={
            "steps": [
                {
                    "step_order": 1,
                    "delay_business_days": 0,
                    "subject_template": "Rewritten after the pause",
                    "body_html_template": "<p>Rewritten</p>",
                }
            ]
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["approval_status"] == "pending"
    assert (await _post(client, headers, campaign_id, "resume")).status_code == 400

    # A paused campaign can be re-approved without losing its paused state.
    approved = await client.post(f"/api/v1/campaigns/{campaign_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_status"] == "approved"
    assert approved.json()["status"] == "paused"

    resumed = await client.post(f"/api/v1/campaigns/{campaign_id}/resume", headers=headers)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "active"


async def test_step_level_approval_requires_every_step(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)
    await _set_workspace_address(client, headers)
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "two-steps@target.com"}
    )
    created = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Two step campaign",
            "audience_type": "contacts",
            "contact_ids": [contact.json()["id"]],
            "steps": [
                {
                    "step_order": 1,
                    "delay_business_days": 0,
                    "subject_template": "First",
                    "body_html_template": "<p>First</p>",
                },
                {
                    "step_order": 2,
                    "delay_business_days": 3,
                    "subject_template": "Second",
                    "body_html_template": "<p>Second</p>",
                },
            ],
        },
    )
    assert created.status_code == 201, created.text
    campaign_id = created.json()["id"]
    assert (await _post(client, headers, campaign_id, "submit")).status_code == 200

    first = await client.post(
        f"/api/v1/campaigns/{campaign_id}/steps/1/approve", headers=headers
    )
    assert first.status_code == 200, first.text
    assert first.json()["approval_status"] == "pending"
    assert first.json()["status"] == "pending_approval"

    blocked = await client.post(f"/api/v1/campaigns/{campaign_id}/launch", headers=headers)
    assert blocked.status_code == 400

    second = await client.post(
        f"/api/v1/campaigns/{campaign_id}/steps/2/approve", headers=headers
    )
    assert second.status_code == 200, second.text
    assert second.json()["approval_status"] == "approved"
    assert second.json()["status"] == "approved"

    launched = await client.post(f"/api/v1/campaigns/{campaign_id}/launch", headers=headers)
    assert launched.status_code == 200, launched.text


async def test_rejecting_a_step_sends_campaign_back_to_draft(
    client, register_account, auth_headers
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "reject-step@target.com"}
    )
    campaign = await _create_campaign(client, headers, [contact.json()["id"]])
    campaign_id = campaign.json()["id"]
    assert (await _post(client, headers, campaign_id, "submit")).status_code == 200

    rejected = await client.post(
        f"/api/v1/campaigns/{campaign_id}/steps/1/reject", headers=headers
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["approval_status"] == "rejected"
    assert rejected.json()["status"] == "draft"
    assert rejected.json()["steps"][0]["approval_status"] == "rejected"
    assert (await _post(client, headers, campaign_id, "launch")).status_code == 400

    # Resubmitting resets the rejected step so it can be reviewed again.
    resubmitted = await client.post(f"/api/v1/campaigns/{campaign_id}/submit", headers=headers)
    assert resubmitted.status_code == 200
    assert resubmitted.json()["steps"][0]["approval_status"] == "pending"
    approved = await client.post(f"/api/v1/campaigns/{campaign_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"


async def test_material_edit_invalidates_approval_but_rename_does_not(
    client, register_account, auth_headers
):
    tokens = await register_account()
    headers = auth_headers(tokens)
    contact = await client.post(
        "/api/v1/contacts", headers=headers, json={"email": "material@target.com"}
    )
    campaign = await _create_campaign(client, headers, [contact.json()["id"]])
    campaign_id = campaign.json()["id"]
    assert (await _post(client, headers, campaign_id, "submit")).status_code == 200
    assert (await _post(client, headers, campaign_id, "approve")).status_code == 200

    renamed = await client.patch(
        f"/api/v1/campaigns/{campaign_id}", headers=headers, json={"name": "Renamed campaign"}
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["approval_status"] == "approved"

    windowed = await client.patch(
        f"/api/v1/campaigns/{campaign_id}",
        headers=headers,
        json={"sending_window": {"days": [1, 2, 3], "start": "09:00", "end": "17:00"}},
    )
    assert windowed.status_code == 200, windowed.text
    assert windowed.json()["approval_status"] == "pending"
    assert (await _post(client, headers, campaign_id, "launch")).status_code == 400
