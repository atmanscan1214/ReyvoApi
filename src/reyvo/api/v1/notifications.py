from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response

from reyvo.api.deps import get_pagination, get_principal, require_roles
from reyvo.core.exceptions import NotFoundError
from reyvo.core.pagination import Pagination
from reyvo.core.tenancy import Principal
from reyvo.db.enums import MemberRole
from reyvo.db.models import Notification
from reyvo.db.session import get_db
from reyvo.schemas.common import Page
from reyvo.schemas.notification import (
    DefaultsRead,
    DefaultsSave,
    NotificationRead,
    PreferencesRead,
    PreferencesSave,
    ReadAllRead,
    UnreadCountRead,
)
from reyvo.services import notification_service

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("", response_model=Page[NotificationRead])
async def list_notifications(
    unread: bool | None = Query(default=None),
    pagination: Pagination = Depends(get_pagination),
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> Page[NotificationRead]:
    items, total = await notification_service.list_notifications(
        session, principal, pagination, unread=unread
    )
    return Page[NotificationRead](
        items=[NotificationRead.model_validate(item) for item in items],
        total=total,
        limit=pagination.capped_limit,
        offset=pagination.offset,
    )


@router.get("/unread-count", response_model=UnreadCountRead)
async def unread_count(
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> UnreadCountRead:
    count = await notification_service.unread_count(
        session, principal.tenant_id, principal.user_id
    )
    return UnreadCountRead(count=count)


@router.post("/read-all", response_model=ReadAllRead)
async def mark_all_read(
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> ReadAllRead:
    updated = await notification_service.mark_all_read(session, principal)
    return ReadAllRead(updated=updated)


@router.post("/{notification_id}/read", response_model=NotificationRead)
async def mark_read(
    notification_id: uuid.UUID,
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> NotificationRead:
    notification = await notification_service.mark_read(
        session, principal, notification_id
    )
    return NotificationRead.model_validate(notification)


@router.get("/preferences", response_model=PreferencesRead)
async def get_preferences(
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> PreferencesRead:
    return await notification_service.get_preferences(session, principal)


@router.put("/preferences", response_model=PreferencesRead)
async def save_preferences(
    payload: PreferencesSave,
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> PreferencesRead:
    return await notification_service.save_preferences(
        session, principal, payload.channels, payload.digest
    )


@router.get("/defaults", response_model=DefaultsRead)
async def get_defaults(
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> DefaultsRead:
    return await notification_service.get_defaults(session, principal)


@router.put("/defaults", response_model=DefaultsRead)
async def save_defaults(
    payload: DefaultsSave,
    session=Depends(get_db),
    principal: Principal = Depends(
        require_roles(MemberRole.OWNER, MemberRole.ADMIN)
    ),
) -> DefaultsRead:
    return await notification_service.save_tenant_defaults(
        session, principal, payload.channels
    )


@router.delete("/{notification_id}", status_code=204)
async def delete_notification(
    notification_id: uuid.UUID,
    session=Depends(get_db),
    principal: Principal = Depends(get_principal),
) -> Response:
    notification = await session.get(Notification, notification_id)
    if (
        notification is None
        or notification.tenant_id != principal.tenant_id
        or notification.user_id != principal.user_id
    ):
        raise NotFoundError("Notification not found.")
    await session.delete(notification)
    await session.commit()
    return Response(status_code=204)
