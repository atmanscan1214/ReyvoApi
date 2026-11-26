"""In-app and email notifications (T44, §5.7.6).

Design rules enforced here:

- A notification row carries only a title, a one-line summary and an app
  link. There is no message-content field anywhere in the model, and
  ``build_email`` repeats only those three fields — so no email
  notification can include the full content of a message (T44's
  done-when rule).
- Preferences are per user (``notification_preferences``) layered over
  tenant-level defaults (``tenants.settings["notification_defaults"]``).
- The digest is strictly opt-in per user (``digest = off | daily | weekly``).
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Iterable
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from reyvo.core.config import get_settings
from reyvo.core.exceptions import (
    BadRequestError,
    NotFoundError,
    ServiceUnavailableError,
)
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.core.utils import utcnow
from reyvo.db.enums import (
    MemberRole,
    MembershipStatus,
    NotificationType,
    UserStatus,
)
from reyvo.db.models import (
    Contact,
    Membership,
    Notification,
    NotificationPreference,
    Plan,
    Tenant,
    User,
)
from reyvo.integrations.email.base import OutboundEmail
from reyvo.integrations.email.smtp import SmtpAdapter
from reyvo.schemas.notification import (
    DefaultsRead,
    NotificationChannels,
    PreferencesRead,
)
from reyvo.services import audit_service

SETTINGS_KEY = "notification_defaults"
DIGEST_CHOICES = ("off", "daily", "weekly")

# Every type except the digest is channel-configurable; the digest is
# governed by the per-user opt-in alone.
DEFAULT_CHANNELS: dict[str, dict[str, bool]] = {
    kind.value: {"in_app": True, "email": True}
    for kind in NotificationType
    if kind is not NotificationType.DIGEST
}


def _channelable_types() -> list[str]:
    return list(DEFAULT_CHANNELS)


def normalize_channels(raw: Any) -> dict[str, dict[str, bool]]:
    """Validate a channel map and return it in canonical form.

    Accepts either plain dicts (from stored JSON) or Pydantic
    ``NotificationChannels`` models (from the API payload).
    """

    if not isinstance(raw, dict):
        raise BadRequestError("Notification channels must be an object.")
    unknown = set(raw) - set(DEFAULT_CHANNELS)
    if unknown:
        raise BadRequestError(
            "Unknown notification type in channels.",
            details={"unknown": sorted(unknown)},
        )
    normalized: dict[str, dict[str, bool]] = {}
    for kind in _channelable_types():
        value = raw.get(kind, DEFAULT_CHANNELS[kind])
        if hasattr(value, "model_dump"):
            value = value.model_dump()
        if not isinstance(value, dict):
            raise BadRequestError(f"Channels for '{kind}' must be an object.")
        normalized[kind] = {
            "in_app": bool(value.get("in_app", True)),
            "email": bool(value.get("email", True)),
        }
    return normalized


def tenant_defaults(tenant: Tenant | None) -> dict[str, dict[str, bool]]:
    """Tenant defaults merged over the built-in defaults."""

    merged = {kind: dict(value) for kind, value in DEFAULT_CHANNELS.items()}
    if tenant is None:
        return merged
    stored = ((tenant.settings or {}).get(SETTINGS_KEY)) or {}
    if not isinstance(stored, dict):
        return merged
    for kind, value in stored.items():
        if kind in merged and isinstance(value, dict):
            merged[kind] = {
                "in_app": bool(value.get("in_app", True)),
                "email": bool(value.get("email", True)),
            }
    return merged


def _effective(
    defaults: dict[str, dict[str, bool]],
    overrides: dict[str, Any],
) -> dict[str, dict[str, bool]]:
    effective: dict[str, dict[str, bool]] = {}
    for kind, base in defaults.items():
        override = overrides.get(kind) if isinstance(overrides, dict) else None
        if isinstance(override, dict):
            effective[kind] = {
                "in_app": bool(override.get("in_app", base["in_app"])),
                "email": bool(override.get("email", base["email"])),
            }
        else:
            effective[kind] = dict(base)
    return effective


def _channels_schema(channels: dict[str, dict[str, bool]]) -> dict[str, NotificationChannels]:
    return {
        kind: NotificationChannels(in_app=value["in_app"], email=value["email"])
        for kind, value in channels.items()
    }


def _partial_schema(raw: Any) -> dict[str, NotificationChannels]:
    """Only the types the user actually overrode (not the merged defaults)."""

    out: dict[str, NotificationChannels] = {}
    if isinstance(raw, dict):
        for kind, value in raw.items():
            if kind in DEFAULT_CHANNELS and isinstance(value, dict):
                out[kind] = NotificationChannels(
                    in_app=bool(value.get("in_app", True)),
                    email=bool(value.get("email", True)),
                )
    return out


# ---------------------------------------------------------------------------
# Tenant defaults and per-user preferences
# ---------------------------------------------------------------------------


async def save_tenant_defaults(
    session: AsyncSession, principal: Principal, channels: Any
) -> DefaultsRead:
    tenant = await session.get(Tenant, principal.tenant_id)
    if tenant is None:
        raise NotFoundError("Workspace not found.")
    normalized = normalize_channels(channels)
    tenant.settings = {**(tenant.settings or {}), SETTINGS_KEY: normalized}
    await audit_service.record(
        session,
        tenant_id=principal.tenant_id,
        action="notification_defaults.updated",
        actor_id=principal.user_id,
        entity_type="tenant",
        entity_id=tenant.id,
        after_data={"channels": normalized},
    )
    await session.commit()
    return DefaultsRead(channels=_channels_schema(tenant_defaults(tenant)))


async def get_defaults(session: AsyncSession, principal: Principal) -> DefaultsRead:
    tenant = await session.get(Tenant, principal.tenant_id)
    return DefaultsRead(channels=_channels_schema(tenant_defaults(tenant)))


async def _preference_row(
    session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> NotificationPreference | None:
    return await session.scalar(
        select(NotificationPreference).where(
            NotificationPreference.tenant_id == tenant_id,
            NotificationPreference.user_id == user_id,
        )
    )


async def get_preferences(session: AsyncSession, principal: Principal) -> PreferencesRead:
    tenant = await session.get(Tenant, principal.tenant_id)
    defaults = tenant_defaults(tenant)
    row = await _preference_row(session, principal.tenant_id, principal.user_id)
    overrides = dict(row.channels or {}) if row is not None else {}
    digest = row.digest if row is not None else "off"
    if digest not in DIGEST_CHOICES:
        digest = "off"
    return PreferencesRead(
        tenant_defaults=_channels_schema(defaults),
        user_overrides=_partial_schema(overrides),
        effective=_channels_schema(_effective(defaults, overrides)),
        digest=digest,  # type: ignore[arg-type]
    )


async def save_preferences(
    session: AsyncSession,
    principal: Principal,
    channels: Any,
    digest: str,
) -> PreferencesRead:
    if digest not in DIGEST_CHOICES:
        raise BadRequestError(
            "Digest must be one of off, daily or weekly.",
            details={"choices": list(DIGEST_CHOICES)},
        )
    normalized = normalize_channels(channels)
    row = await _preference_row(session, principal.tenant_id, principal.user_id)
    if row is None:
        row = NotificationPreference(
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            channels=normalized,
            digest=digest,
        )
        session.add(row)
    else:
        row.channels = normalized
        row.digest = digest
    await session.commit()
    return await get_preferences(session, principal)


# ---------------------------------------------------------------------------
# Feed queries
# ---------------------------------------------------------------------------


async def list_notifications(
    session: AsyncSession,
    principal: Principal,
    pagination: Pagination,
    *,
    unread: bool | None = None,
) -> tuple[list[Notification], int]:
    filters = [
        Notification.tenant_id == principal.tenant_id,
        Notification.user_id == principal.user_id,
    ]
    if unread is True:
        filters.append(Notification.read_at.is_(None))
    elif unread is False:
        filters.append(Notification.read_at.is_not(None))

    total = int(
        await session.scalar(
            select(func.count()).select_from(Notification).where(*filters)
        )
        or 0
    )
    items = list(
        (
            await session.scalars(
                select(Notification)
                .where(*filters)
                .order_by(Notification.created_at.desc())
                .limit(pagination.capped_limit)
                .offset(pagination.offset)
            )
        ).all()
    )
    return items, total


async def unread_count(
    session: AsyncSession, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.tenant_id == tenant_id,
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
        )
        or 0
    )


async def mark_read(
    session: AsyncSession, principal: Principal, notification_id: uuid.UUID
) -> Notification:
    notification = await session.get(Notification, notification_id)
    if (
        notification is None
        or notification.tenant_id != principal.tenant_id
        or notification.user_id != principal.user_id
    ):
        raise NotFoundError("Notification not found.")
    if notification.read_at is None:
        notification.read_at = utcnow()
        await session.commit()
    return notification


async def mark_all_read(session: AsyncSession, principal: Principal) -> int:
    result = await session.execute(
        select(Notification).where(
            Notification.tenant_id == principal.tenant_id,
            Notification.user_id == principal.user_id,
            Notification.read_at.is_(None),
        )
    )
    now = utcnow()
    count = 0
    for notification in result.scalars():
        notification.read_at = now
        count += 1
    if count:
        await session.commit()
    return count


# ---------------------------------------------------------------------------
# Producing notifications
# ---------------------------------------------------------------------------


async def _recipients(
    session: AsyncSession,
    tenant_id: uuid.UUID,
    roles: Iterable[MemberRole] | None,
) -> list[tuple[uuid.UUID, str, str]]:
    """Active members of the workspace (optionally role-filtered).

    Returns ``(user_id, email, full_name)`` triples.
    """

    stmt = (
        select(User.id, User.email, User.full_name)
        .join(Membership, Membership.user_id == User.id)
        .where(
            Membership.tenant_id == tenant_id,
            Membership.status == MembershipStatus.ACTIVE,
            User.status.in_([UserStatus.ACTIVE, UserStatus.VERIFIED]),
        )
        .order_by(User.created_at)
    )
    if roles is not None:
        stmt = stmt.where(Membership.role.in_(list(roles)))
    return [(row[0], row[1], row[2]) for row in (await session.execute(stmt)).all()]


async def notify(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    type: NotificationType,
    title: str,
    summary: str,
    link: str,
    roles: Iterable[MemberRole] | None = None,
    dedupe: timedelta | None = None,
) -> list[Notification]:
    """Create one notification per recipient and email it when enabled.

    Rows are flushed only — the caller's transaction commits them, so a
    failed producer rolls its notifications back with it. ``dedupe``
    suppresses recipients who already received this notification type
    within the window.
    """

    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return []
    recipients = await _recipients(session, tenant_id, roles)
    if not recipients:
        return []

    user_ids = [row[0] for row in recipients]
    defaults = tenant_defaults(tenant)
    overrides = {
        row[0]: (row[1] or {})
        for row in (
            await session.execute(
                select(NotificationPreference.user_id, NotificationPreference.channels).where(
                    NotificationPreference.tenant_id == tenant_id,
                    NotificationPreference.user_id.in_(user_ids),
                )
            )
        ).all()
    }

    skip: set[uuid.UUID] = set()
    if dedupe is not None:
        recent = (
            await session.execute(
                select(Notification.user_id).where(
                    Notification.tenant_id == tenant_id,
                    Notification.user_id.in_(user_ids),
                    Notification.type == type,
                    Notification.created_at >= utcnow() - dedupe,
                )
            )
        ).scalars()
        skip = set(recent)

    safe_title = title.strip()[:255] or "Notification"
    safe_summary = summary.strip()[:500]
    safe_link = link.strip()[:500] or "/app"

    pending: list[tuple[Notification, dict[str, bool], str, str]] = []
    created: list[Notification] = []
    for user_id, email, full_name in recipients:
        if user_id in skip:
            continue
        channels = _effective(defaults, overrides.get(user_id, {})).get(
            type.value, DEFAULT_CHANNELS[type.value]
        )
        if not channels["in_app"] and not channels["email"]:
            continue
        row = Notification(
            tenant_id=tenant_id,
            user_id=user_id,
            type=type,
            title=safe_title,
            summary=safe_summary,
            link=safe_link,
            # Email-only recipients get an already-read row: the event stays
            # visible under "All" but never counts as unread.
            read_at=None if channels["in_app"] else utcnow(),
        )
        session.add(row)
        created.append(row)
        if channels["email"]:
            pending.append((row, channels, email, full_name))

    if not created:
        return created
    await session.flush()

    for row, _channels, email, full_name in pending:
        row.email_status = await _send_notification_email(
            row, to_email=email, user_name=full_name, tenant_name=tenant.name
        )
    await session.flush()
    return created


async def notify_quota_warning(session: AsyncSession, *, tenant_id: uuid.UUID) -> None:
    """Warn owners/admins when contacts reach 80% of the plan limit."""

    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return
    plan = await session.scalar(select(Plan).where(Plan.code == tenant.plan_code))
    if plan is None:
        return
    raw_limit = (plan.limits or {}).get("contacts")
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return
    if limit <= 0:
        return
    used = int(
        await session.scalar(
            select(func.count()).select_from(Contact).where(Contact.tenant_id == tenant_id)
        )
        or 0
    )
    if used < limit * 0.8:
        return
    await notify(
        session,
        tenant_id=tenant_id,
        type=NotificationType.QUOTA_WARNING,
        title="Contact limit warning",
        summary=f"{used} of {limit} contacts used on the {plan.code} plan.",
        link="/app/billing",
        roles={MemberRole.OWNER, MemberRole.ADMIN},
        dedupe=timedelta(hours=24),
    )


# ---------------------------------------------------------------------------
# Email delivery (title + summary + link only — never message content)
# ---------------------------------------------------------------------------


def build_email(
    notification: Notification,
    *,
    to_email: str,
    user_name: str,
    tenant_name: str,
) -> OutboundEmail:
    """Build the notification email.

    Only the notification's title, one-line summary and app link are
    included. There is deliberately no content parameter — a message body
    cannot leak into a notification email.
    """

    settings = get_settings()
    base = settings.app_public_url.rstrip("/")
    url = f"{base}{notification.link}"
    manage_url = f"{base}/app/notifications"
    greeting = user_name.split()[0] if user_name.strip() else "there"
    safe_greeting = html.escape(greeting)
    safe_title = html.escape(notification.title)
    safe_summary = html.escape(notification.summary)
    safe_url = html.escape(url, quote=True)
    safe_manage = html.escape(manage_url, quote=True)
    safe_tenant = html.escape(tenant_name)
    return OutboundEmail(
        to_email=to_email,
        subject=notification.title[:255],
        body_text=(
            f"Hi {greeting},\n\n"
            f"{notification.title}\n"
            f"{notification.summary}\n\n"
            f"Open Reyvo: {url}\n\n"
            f"You are receiving this for {tenant_name} because notifications are "
            f"enabled for your account.\n"
            f"Manage preferences: {manage_url}\n"
        ),
        body_html=(
            f"<p>Hi {safe_greeting},</p>"
            f"<p><strong>{safe_title}</strong><br>{safe_summary}</p>"
            f'<p><a href="{safe_url}">Open Reyvo</a></p>'
            f"<p>You are receiving this for <strong>{safe_tenant}</strong> because "
            "notifications are enabled for your account.<br>"
            f'<a href="{safe_manage}">Manage preferences</a></p>'
        ),
        from_name="Reyvo",
    )


async def _send_notification_email(
    notification: Notification,
    *,
    to_email: str,
    user_name: str,
    tenant_name: str,
) -> str:
    """Best-effort delivery — never raises into the producer."""

    message = build_email(
        notification, to_email=to_email, user_name=user_name, tenant_name=tenant_name
    )
    try:
        await SmtpAdapter().send_email(access_token="", email=message)
    except ServiceUnavailableError:
        return "not_configured"
    except Exception:  # noqa: BLE001 - delivery is best effort
        return "failed"
    return "sent"


# ---------------------------------------------------------------------------
# Digest (opt-in, run by the worker's daily cron)
# ---------------------------------------------------------------------------


async def run_digests(session: AsyncSession) -> dict[str, int]:
    """Send the opt-in daily/weekly digest to opted-in users.

    Weekly digests only fire on Mondays; both cadences skip a user who
    already received a digest inside the current window. The digest email
    lists notification titles and app links only.
    """

    now = utcnow()
    is_monday = now.weekday() == 0
    result = {"sent": 0, "skipped": 0, "quiet": 0, "failed": 0}

    prefs = (
        (
            await session.execute(
                select(NotificationPreference).where(
                    NotificationPreference.digest != "off"
                )
            )
        )
        .scalars()
        .all()
    )

    for pref in prefs:
        window = timedelta(days=7 if pref.digest == "weekly" else 1)
        try:
            if pref.digest == "weekly" and not is_monday:
                result["skipped"] += 1
                continue

            existing = await session.scalar(
                select(Notification.id).where(
                    Notification.tenant_id == pref.tenant_id,
                    Notification.user_id == pref.user_id,
                    Notification.type == NotificationType.DIGEST,
                    Notification.created_at >= now - window,
                )
            )
            if existing is not None:
                result["skipped"] += 1
                continue

            items = list(
                (
                    await session.scalars(
                        select(Notification)
                        .where(
                            Notification.tenant_id == pref.tenant_id,
                            Notification.user_id == pref.user_id,
                            Notification.read_at.is_(None),
                            Notification.created_at >= now - window,
                            Notification.type != NotificationType.DIGEST,
                        )
                        .order_by(Notification.created_at.desc())
                        .limit(5)
                    )
                ).all()
            )
            if not items:
                result["quiet"] += 1
                continue

            total = int(
                await session.scalar(
                    select(func.count())
                    .select_from(Notification)
                    .where(
                        Notification.tenant_id == pref.tenant_id,
                        Notification.user_id == pref.user_id,
                        Notification.read_at.is_(None),
                        Notification.created_at >= now - window,
                        Notification.type != NotificationType.DIGEST,
                    )
                )
                or 0
            )

            tenant = await session.get(Tenant, pref.tenant_id)
            user = await session.get(User, pref.user_id)
            if tenant is None or user is None:
                result["skipped"] += 1
                continue

            cadence = "weekly" if pref.digest == "weekly" else "daily"
            unread_label = f"{total} unread notification{'s' if total != 1 else ''}"
            row = Notification(
                tenant_id=pref.tenant_id,
                user_id=pref.user_id,
                type=NotificationType.DIGEST,
                title=f"Your {cadence} digest",
                summary=f"{unread_label} since your last check.",
                link="/app/notifications",
            )
            session.add(row)
            await session.flush()

            base = get_settings().app_public_url.rstrip("/")
            lines = "\n".join(
                f"- {item.title}: {base}{item.link}" for item in items
            )
            more = (
                f"\n(+{total - len(items)} more in the app)"
                if total > len(items)
                else ""
            )
            message = OutboundEmail(
                to_email=user.email,
                subject=f"Your {cadence} digest · {tenant.name}",
                body_text=(
                    f"Hi {user.full_name.split()[0] if user.full_name.strip() else 'there'},\n\n"
                    f"You have {total} unread notification{'s' if total != 1 else ''} "
                    f"in {tenant.name}:\n\n{lines}{more}\n\n"
                    f"Open Reyvo: {base}/app/notifications\n"
                ),
                body_html=(
                    "<p>You have "
                    f"<strong>{total}</strong> unread notification{'s' if total != 1 else ''} "
                    f"in {html.escape(tenant.name)}:</p>"
                    "<ul>"
                    + "".join(
                        f'<li><a href="{html.escape(f"{base}{item.link}", quote=True)}">'
                        f"{html.escape(item.title)}</a></li>"
                        for item in items
                    )
                    + "</ul>"
                    f'<p><a href="{html.escape(f"{base}/app/notifications", quote=True)}">'
                    "Open Reyvo</a></p>"
                ),
                from_name="Reyvo",
            )
            try:
                await SmtpAdapter().send_email(access_token="", email=message)
                row.email_status = "sent"
            except ServiceUnavailableError:
                row.email_status = "not_configured"
            except Exception:  # noqa: BLE001 - digest delivery is best effort
                row.email_status = "failed"
            await session.commit()
            result["sent"] += 1
        except Exception:  # noqa: BLE001 - one user must not break the run
            await session.rollback()
            result["failed"] += 1

    return result
