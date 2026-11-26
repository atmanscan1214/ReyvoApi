from __future__ import annotations

from datetime import timedelta

from reyvo.core.utils import utcnow
from reyvo.db.models import User
from sqlalchemy import select


async def _user(app, email: str = "owner@example.com") -> User:
    session_factory = app.state.session_factory
    async with session_factory() as session:
        return await session.scalar(select(User).where(User.email == email))


async def test_register_issues_a_verification_link_and_verification_unlocks_login(
    client, register_account, auth_headers, app
):
    tokens = await register_account()
    headers = auth_headers(tokens)

    user = await _user(app)
    assert user.verification_token
    assert user.verification_expires_at is not None
    assert user.email_verified_at is None

    verified = await client.post(
        "/api/v1/auth/verify-email", json={"token": user.verification_token}
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["email_verified_at"] is not None

    # A verified account can still sign in and read its profile.
    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["user"]["email_verified_at"] is not None

    relogin = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert relogin.status_code == 200, relogin.text

    replay = await client.post(
        "/api/v1/auth/verify-email", json={"token": user.verification_token}
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "verification_invalid"


async def test_resend_verification_rotates_the_token(client, register_account, app):
    await register_account()
    first = await _user(app)

    response = await client.post(
        "/api/v1/auth/resend-verification", json={"email": "owner@example.com"}
    )
    assert response.status_code == 200

    second = await _user(app)
    assert second.verification_token
    assert second.verification_token != first.verification_token

    # Unknown addresses get the same generic response.
    unknown = await client.post(
        "/api/v1/auth/resend-verification", json={"email": "nobody@example.com"}
    )
    assert unknown.status_code == 200
    assert "if that address" in unknown.json()["message"].lower()


async def test_profile_update_changes_the_display_name(client, register_account, auth_headers):
    tokens = await register_account()
    headers = auth_headers(tokens)

    response = await client.patch(
        "/api/v1/auth/me", headers=headers, json={"full_name": "Avery Renamed"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["full_name"] == "Avery Renamed"

    blank = await client.patch("/api/v1/auth/me", headers=headers, json={"full_name": "   "})
    assert blank.status_code == 400

    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["user"]["full_name"] == "Avery Renamed"


async def test_email_change_requires_the_password_and_confirms_once(
    client, register_account, auth_headers, app
):
    tokens = await register_account()
    headers = auth_headers(tokens)

    wrong = await client.post(
        "/api/v1/auth/email-change",
        headers=headers,
        json={"email": "new@example.com", "current_password": "wrong-password"},
    )
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == "current_password_invalid"

    requested = await client.post(
        "/api/v1/auth/email-change",
        headers=headers,
        json={
            "email": "New@Example.com",
            "current_password": "correct-horse-battery-staple",
        },
    )
    assert requested.status_code == 200, requested.text
    assert requested.json()["pending_email"] == "new@example.com"

    user = await _user(app)
    token = user.email_change_token
    assert token
    assert user.pending_email == "new@example.com"
    # The current sign-in address keeps working until the link is confirmed.
    assert user.email == "owner@example.com"

    confirmed = await client.post(
        "/api/v1/auth/email-change/confirm", json={"token": token}
    )
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["email"] == "new@example.com"

    # Confirming revokes every existing session.
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 401

    old_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert old_login.status_code == 401
    new_login = await client.post(
        "/api/v1/auth/login",
        json={"email": "new@example.com", "password": "correct-horse-battery-staple"},
    )
    assert new_login.status_code == 200, new_login.text

    replay = await client.post(
        "/api/v1/auth/email-change/confirm", json={"token": token}
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "email_change_invalid"


async def test_pending_email_is_visible_and_can_be_cancelled(
    client, register_account, auth_headers
):
    tokens = await register_account()
    headers = auth_headers(tokens)

    requested = await client.post(
        "/api/v1/auth/email-change",
        headers=headers,
        json={
            "email": "pending@example.com",
            "current_password": "correct-horse-battery-staple",
        },
    )
    assert requested.status_code == 200, requested.text

    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["user"]["pending_email"] == "pending@example.com"
    assert me.json()["user"]["pending_email_expires_at"] is not None

    cancelled = await client.delete("/api/v1/auth/email-change", headers=headers)
    assert cancelled.status_code == 204

    me = await client.get("/api/v1/auth/me", headers=headers)
    assert me.json()["user"]["pending_email"] is None
    # The current address is untouched and still signs in.
    login = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert login.status_code == 200


async def test_email_change_rejects_an_address_already_in_use(
    client, register_account, auth_headers
):
    await register_account()
    tokens = await register_account(
        email="second@example.com", agency_name="Second Staffing"
    )
    headers = auth_headers(tokens)

    response = await client.post(
        "/api/v1/auth/email-change",
        headers=headers,
        json={
            "email": "owner@example.com",
            "current_password": "correct-horse-battery-staple",
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_taken"


async def test_password_reset_is_single_use_and_revokes_sessions(
    client, register_account, auth_headers, app
):
    tokens = await register_account()
    headers = auth_headers(tokens)

    unknown = await client.post(
        "/api/v1/auth/password/forgot", json={"email": "nobody@example.com"}
    )
    assert unknown.status_code == 200

    requested = await client.post(
        "/api/v1/auth/password/forgot", json={"email": "owner@example.com"}
    )
    assert requested.status_code == 200

    user = await _user(app)
    token = user.password_reset_token
    assert token
    assert user.password_reset_expires_at is not None

    reset = await client.post(
        "/api/v1/auth/password/reset",
        json={"token": token, "password": "a-brand-new-password-123"},
    )
    assert reset.status_code == 200, reset.text

    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 401

    old = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "correct-horse-battery-staple"},
    )
    assert old.status_code == 401
    new = await client.post(
        "/api/v1/auth/login",
        json={"email": "owner@example.com", "password": "a-brand-new-password-123"},
    )
    assert new.status_code == 200, new.text

    replay = await client.post(
        "/api/v1/auth/password/reset",
        json={"token": token, "password": "another-password-456"},
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "reset_invalid"


async def test_expired_password_reset_token_is_rejected(
    client, register_account, app
):
    await register_account()
    await client.post("/api/v1/auth/password/forgot", json={"email": "owner@example.com"})

    session_factory = app.state.session_factory
    async with session_factory() as session:
        user = await session.scalar(select(User).where(User.email == "owner@example.com"))
        token = user.password_reset_token
        user.password_reset_expires_at = utcnow() - timedelta(minutes=1)
        await session.commit()

    response = await client.post(
        "/api/v1/auth/password/reset",
        json={"token": token, "password": "a-brand-new-password-123"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "reset_expired"
