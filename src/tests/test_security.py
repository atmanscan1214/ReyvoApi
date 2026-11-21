from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
import uuid
from datetime import UTC, datetime

import pytest
from reyvo.core.security import decrypt_secret
from reyvo.db.models import AuditLog, User
from reyvo.services import security_service
from sqlalchemy import select


def _totp(secret: str, timestamp: float | None = None) -> str:
    counter = int((timestamp or time.time()) // 30)
    key = base64.b32decode(secret + "=" * (-len(secret) % 8), casefold=True)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def _invalid_code(secret: str, timestamp: float | None = None) -> str:
    accepted = {_totp(secret, (timestamp or time.time()) + offset * 30) for offset in (-1, 0, 1)}
    return next(f"{code:06d}" for code in range(1_000_000) if f"{code:06d}" not in accepted)


@pytest.mark.asyncio
async def test_sessions_are_listed_and_revocation_ends_access(
    client, register_account, auth_headers
):
    first = await register_account()
    first_headers = auth_headers(first)
    second_response = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert second_response.status_code == 200
    second = second_response.json()
    second_headers = auth_headers(second)

    sessions_response = await client.get("/api/v1/auth/sessions", headers=second_headers)
    assert sessions_response.status_code == 200
    sessions = sessions_response.json()
    assert len(sessions) == 2
    current = next(item for item in sessions if item["current"])
    other = next(item for item in sessions if not item["current"])

    revoked = await client.delete(
        f"/api/v1/auth/sessions/{other['id']}",
        headers=second_headers,
    )
    assert revoked.status_code == 200
    assert revoked.json() == {"revoked": True, "current": False}
    assert (await client.get("/api/v1/auth/me", headers=first_headers)).status_code == 401

    remaining = await client.get("/api/v1/auth/sessions", headers=second_headers)
    assert [item["id"] for item in remaining.json()] == [current["id"]]


@pytest.mark.asyncio
async def test_password_change_checks_current_password_and_revokes_other_sessions(
    client, register_account, auth_headers
):
    current = await register_account()
    old_session = (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
        )
    ).json()

    invalid = await client.post(
        "/api/v1/auth/password/change",
        headers=auth_headers(current),
        json={
            "current_password": "wrong-password",
            "new_password": "new-correct-horse-battery",
        },
    )
    assert invalid.status_code == 401
    assert invalid.json()["error"]["code"] == "current_password_invalid"

    changed = await client.post(
        "/api/v1/auth/password/change",
        headers=auth_headers(current),
        json={
            "current_password": "correct-horse-battery-staple",
            "new_password": "new-correct-horse-battery",
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["revoked_sessions"] == 1
    assert (await client.get("/api/v1/auth/me", headers=auth_headers(current))).status_code == 200
    old_session_profile = await client.get(
        "/api/v1/auth/me",
        headers=auth_headers(old_session),
    )
    assert old_session_profile.status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/v1/auth/login",
            json={"email": "owner@example.com", "password": "new-correct-horse-battery"},
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_mfa_enrollment_is_encrypted_and_login_requires_single_use_challenge(
    client, register_account, auth_headers, app, monkeypatch
):
    fixed_timestamp = (int(time.time() // 30) + 10) * 30 + 5
    clock = {"value": datetime.fromtimestamp(fixed_timestamp, UTC)}
    monkeypatch.setattr(security_service, "utcnow", lambda: clock["value"])
    owner = await register_account()
    headers = auth_headers(owner)
    enrollment = await client.post("/api/v1/auth/mfa/enroll", headers=headers, json={})
    assert enrollment.status_code == 200, enrollment.text
    secret = enrollment.json()["secret"]

    session_factory = app.state.session_factory
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "owner@example.com"))
        stored_pending_secret = user.mfa_pending_secret_enc
        assert stored_pending_secret != secret
        assert decrypt_secret(stored_pending_secret) == secret

    invalid_code = _invalid_code(secret, fixed_timestamp)
    invalid_enrollment = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=headers,
        json={"code": invalid_code},
    )
    assert invalid_enrollment.status_code == 401
    assert invalid_enrollment.json()["error"]["code"] == "mfa_code_invalid"

    enabled = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=headers,
        json={"code": _totp(secret, fixed_timestamp)},
    )
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["enabled"] is True

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert login.status_code == 200
    challenge = login.json()
    assert challenge["mfa_required"] is True
    assert "access_token" not in challenge

    bad_code = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={"challenge_id": challenge["challenge_id"], "code": invalid_code},
    )
    assert bad_code.status_code == 401
    assert bad_code.json()["error"]["code"] == "mfa_code_invalid"

    valid_code = _totp(secret, fixed_timestamp + 30)
    login_pair = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={
            "challenge_id": challenge["challenge_id"],
            "code": valid_code,
        },
    )
    assert login_pair.status_code == 200, login_pair.text
    authenticated_headers = auth_headers(login_pair.json())
    assert (await client.get("/api/v1/auth/me", headers=authenticated_headers)).status_code == 200

    replayed = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={
            "challenge_id": challenge["challenge_id"],
            "code": _totp(secret, fixed_timestamp + 30),
        },
    )
    assert replayed.status_code == 409
    assert replayed.json()["error"]["code"] == "mfa_challenge_used"

    next_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    reused_code = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={
            "challenge_id": next_login.json()["challenge_id"],
            "code": valid_code,
        },
    )
    assert reused_code.status_code == 401
    assert reused_code.json()["error"]["code"] == "mfa_code_invalid"

    clock["value"] = datetime.fromtimestamp(fixed_timestamp + 30, UTC)
    next_login_pair = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={
            "challenge_id": next_login.json()["challenge_id"],
            "code": _totp(secret, fixed_timestamp + 60),
        },
    )
    assert next_login_pair.status_code == 200
    clock["value"] = datetime.fromtimestamp(fixed_timestamp + 60, UTC)
    disabled = await client.post(
        "/api/v1/auth/mfa/disable",
        headers=headers,
        json={"code": _totp(secret, fixed_timestamp + 90)},
    )
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["enabled"] is False
    assert (
        await client.get(
            "/api/v1/auth/me",
            headers=auth_headers(next_login_pair.json()),
        )
    ).status_code == 401


@pytest.mark.asyncio
async def test_platform_admin_must_complete_mfa_setup_before_sign_in(
    client, register_account, app
):
    await register_account()
    session_factory = app.state.session_factory
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "owner@example.com"))
        user.is_platform_admin = True
        await session.commit()

    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert login.status_code == 200
    challenge = login.json()
    assert challenge["setup_required"] is True
    assert "access_token" not in challenge

    setup = await client.post(
        "/api/v1/auth/mfa/setup",
        json={"challenge_id": challenge["challenge_id"]},
    )
    assert setup.status_code == 200, setup.text
    secret = setup.json()["secret"]
    verified = await client.post(
        "/api/v1/auth/mfa/challenge",
        json={
            "challenge_id": challenge["challenge_id"],
            "code": _totp(secret, time.time() + 30),
        },
    )
    assert verified.status_code == 200, verified.text

    headers = {"Authorization": f"Bearer {verified.json()['access_token']}"}
    disabled = await client.post(
        "/api/v1/auth/mfa/disable",
        headers=headers,
        json={"code": _totp(secret, time.time() + 60)},
    )
    assert disabled.status_code == 400


@pytest.mark.asyncio
async def test_mfa_challenge_locks_after_five_incorrect_codes(
    client, register_account, auth_headers
):
    owner = await register_account()
    headers = auth_headers(owner)
    enrollment = await client.post("/api/v1/auth/mfa/enroll", headers=headers, json={})
    secret = enrollment.json()["secret"]
    enabled = await client.post(
        "/api/v1/auth/mfa/verify",
        headers=headers,
        json={"code": _totp(secret)},
    )
    assert enabled.status_code == 200
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    challenge_id = login.json()["challenge_id"]
    invalid_code = _invalid_code(secret)

    responses = []
    for _ in range(5):
        responses.append(
            await client.post(
                "/api/v1/auth/mfa/challenge",
                json={"challenge_id": challenge_id, "code": invalid_code},
            )
        )
    assert all(response.status_code == 401 for response in responses)
    assert responses[-1].json()["error"]["code"] == "mfa_challenge_locked"


@pytest.mark.asyncio
async def test_tenant_audit_search_includes_platform_admin_actions_and_safe_csv_export(
    client, register_account, auth_headers, app
):
    owner = await register_account()
    headers = auth_headers(owner)
    session_factory = app.state.session_factory
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "owner@example.com"))
        user.is_platform_admin = True
        session.add(
            AuditLog(
                tenant_id=uuid.UUID(owner["tenant"]["id"]),
                actor_type="user",
                actor_id=user.id,
                action="=1+1",
            )
        )
        await session.commit()

    updated = await client.patch(
        f"/api/v1/admin/tenants/{owner['tenant']['id']}",
        headers=headers,
        json={"name": "Acme Staffing Updated"},
    )
    assert updated.status_code == 200, updated.text

    searched = await client.get(
        "/api/v1/tenants/current/audit-logs",
        headers=headers,
        params={"search": "admin.tenant_updated", "actor_type": "platform_admin"},
    )
    assert searched.status_code == 200
    assert searched.json()["total"] == 1
    assert searched.json()["items"][0]["actor_type"] == "platform_admin"

    exported = await client.get(
        "/api/v1/tenants/current/audit-logs/export",
        headers=headers,
        params={"search": "=1+1"},
    )
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert "'=1+1" in exported.text
