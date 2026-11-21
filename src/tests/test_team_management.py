from __future__ import annotations

import uuid

from reyvo.db.models import Invitation, Membership
from sqlalchemy import select


def _token_from_link(invitation: dict) -> str:
    return invitation["invite_url"].rsplit("/", 1)[-1]


async def _create_invitation(client, headers, *, email: str, role: str = "member"):
    response = await client.post(
        "/api/v1/tenants/current/invitations",
        headers=headers,
        json={"email": email, "role": role},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_invitation_accept_creates_user_and_membership(
    app, client, register_account, auth_headers
):
    owner = await register_account()
    headers = auth_headers(owner)
    invitation = await _create_invitation(
        client, headers, email="new.member@example.com", role="admin"
    )
    token = _token_from_link(invitation)

    public = await client.get(f"/api/v1/invites/{token}")
    assert public.status_code == 200
    assert public.json()["status"] == "pending"
    assert public.json()["account_exists"] is False
    assert public.json()["tenant_name"] == "Acme Staffing"

    accepted = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"full_name": "New Member", "password": "new-member-password-123"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["status"] == "accepted"
    assert accepted.json()["role"] == "admin"

    async with app.state.session_factory() as session:
        stored = await session.scalar(
            select(Invitation).where(Invitation.email == "new.member@example.com")
        )
        membership = await session.scalar(
            select(Membership).where(
                Membership.tenant_id == uuid.UUID(owner["tenant"]["id"]),
                Membership.user_id == stored.accepted_user_id,
            )
        )
        assert stored is not None
        assert token not in stored.token_hash
        assert membership is not None
        assert membership.role.value == "admin"
        assert membership.status.value == "active"

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "new.member@example.com", "password": "new-member-password-123"},
    )
    assert login.status_code == 200, login.text
    member_headers = auth_headers(login.json())
    profile = await client.get("/api/v1/auth/me", headers=member_headers)
    assert profile.json()["role"] == "admin"

    replay = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"full_name": "New Member", "password": "new-member-password-123"},
    )
    assert replay.status_code == 410
    assert replay.json()["error"]["code"] == "invite_accepted"


async def test_existing_account_must_confirm_password_to_accept(
    client, register_account, auth_headers
):
    owner = await register_account()
    existing = await register_account(
        email="existing.member@example.com",
        password="existing-password-123",
        agency_name="Other Agency",
    )
    invitation = await _create_invitation(
        client,
        auth_headers(owner),
        email="existing.member@example.com",
    )
    token = _token_from_link(invitation)

    public = await client.get(f"/api/v1/invites/{token}")
    assert public.json()["account_exists"] is True

    wrong_password = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"password": "wrong-password-123"},
    )
    assert wrong_password.status_code == 401

    accepted = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"password": "existing-password-123"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["email"] == "existing.member@example.com"

    login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "existing.member@example.com",
            "password": "existing-password-123",
            "tenant_slug": owner["tenant"]["slug"],
        },
    )
    assert login.status_code == 200, login.text
    assert existing["tenant"]["slug"] != owner["tenant"]["slug"]


async def test_resend_rotates_token_and_revoke_invalidates_link(
    client, register_account, auth_headers
):
    owner = await register_account()
    headers = auth_headers(owner)
    invitation = await _create_invitation(client, headers, email="invitee@example.com")
    old_token = _token_from_link(invitation)

    resent = await client.post(
        f"/api/v1/tenants/current/invitations/{invitation['id']}/resend",
        headers=headers,
        json={},
    )
    assert resent.status_code == 200, resent.text
    new_token = _token_from_link(resent.json())
    assert new_token != old_token
    assert (await client.get(f"/api/v1/invites/{old_token}")).status_code == 404
    assert (await client.get(f"/api/v1/invites/{new_token}")).status_code == 200

    revoked = await client.delete(
        f"/api/v1/tenants/current/invitations/{invitation['id']}",
        headers=headers,
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"
    invalidated = await client.get(f"/api/v1/invites/{new_token}")
    assert invalidated.status_code == 410
    assert invalidated.json()["error"]["code"] == "invite_revoked"

    listing = await client.get(
        "/api/v1/tenants/current/invitations",
        headers=headers,
    )
    assert listing.json()[0]["status"] == "revoked"


async def test_last_owner_cannot_be_removed_or_demoted_and_role_changes_are_audited(
    client, register_account, auth_headers
):
    owner = await register_account()
    owner_headers = auth_headers(owner)
    invitation = await _create_invitation(
        client, owner_headers, email="second.owner@example.com", role="owner"
    )
    token = _token_from_link(invitation)
    accepted = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"full_name": "Second Owner", "password": "second-owner-password-123"},
    )
    assert accepted.status_code == 200, accepted.text

    second_login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "second.owner@example.com",
            "password": "second-owner-password-123",
            "tenant_slug": owner["tenant"]["slug"],
        },
    )
    assert second_login.status_code == 200, second_login.text
    second_headers = auth_headers(second_login.json())
    members = await client.get("/api/v1/tenants/current/members", headers=owner_headers)
    original = next(row for row in members.json() if row["email"] == "owner@example.com")
    second = next(row for row in members.json() if row["email"] == "second.owner@example.com")

    changed = await client.patch(
        f"/api/v1/tenants/current/members/{second['membership_id']}",
        headers=owner_headers,
        json={"role": "admin"},
    )
    assert changed.status_code == 200, changed.text
    audit = await client.get(
        "/api/v1/tenants/current/audit-logs?action=membership.role_changed",
        headers=owner_headers,
    )
    assert audit.json()["total"] == 1
    assert audit.json()["items"][0]["before_data"] == {"role": "owner"}
    assert audit.json()["items"][0]["after_data"] == {"role": "admin"}

    promote = await client.patch(
        f"/api/v1/tenants/current/members/{second['membership_id']}",
        headers=owner_headers,
        json={"role": "owner"},
    )
    assert promote.status_code == 200, promote.text
    remove_first = await client.delete(
        f"/api/v1/tenants/current/members/{original['membership_id']}",
        headers=owner_headers,
    )
    assert remove_first.status_code == 200, remove_first.text

    demote_last = await client.patch(
        f"/api/v1/tenants/current/members/{second['membership_id']}",
        headers=second_headers,
        json={"role": "member"},
    )
    assert demote_last.status_code == 400
    remove_last = await client.delete(
        f"/api/v1/tenants/current/members/{second['membership_id']}",
        headers=second_headers,
    )
    assert remove_last.status_code == 400
    assert "at least one owner" in remove_last.json()["error"]["message"]


async def test_admin_can_invite_members_but_cannot_grant_elevated_roles(
    client, register_account, auth_headers
):
    owner = await register_account()
    owner_headers = auth_headers(owner)
    invitation = await _create_invitation(
        client, owner_headers, email="admin@example.com", role="admin"
    )
    token = _token_from_link(invitation)
    accepted = await client.post(
        f"/api/v1/invites/{token}/accept",
        json={"full_name": "Workspace Admin", "password": "workspace-admin-password-123"},
    )
    assert accepted.status_code == 200, accepted.text
    admin_login = await client.post(
        "/api/v1/auth/login",
        json={
            "email": "admin@example.com",
            "password": "workspace-admin-password-123",
            "tenant_slug": owner["tenant"]["slug"],
        },
    )
    assert admin_login.status_code == 200, admin_login.text
    admin_headers = auth_headers(admin_login.json())

    member_invite = await client.post(
        "/api/v1/tenants/current/invitations",
        headers=admin_headers,
        json={"email": "member@example.com", "role": "member"},
    )
    assert member_invite.status_code == 201, member_invite.text
    elevated_invite = await client.post(
        "/api/v1/tenants/current/invitations",
        headers=admin_headers,
        json={"email": "another-admin@example.com", "role": "admin"},
    )
    assert elevated_invite.status_code == 403
