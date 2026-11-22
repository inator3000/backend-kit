"""HTTP routes of the bell and of Settings → Notifications, all for the
signed-in user: their inbox, its unread count, read state, and what they
are told about on which channel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..api_models import StrictResponseModel
from ..datetimes import iana_timezone
from ..validation import StrictRequestModel
from .events import Channel
from .service import MAX_PAGE, Notifier, QuietHours

CHANNEL_LABELS: dict[Channel, str] = {Channel.INBOX: "In app", Channel.PUSH: "Push"}


class NotificationOut(StrictResponseModel):
    id: UUID
    event: str
    title: str
    body: str
    url: str | None
    workspace_id: UUID | None
    created_at: datetime
    read_at: datetime | None


class NotificationPageOut(StrictResponseModel):
    items: list[NotificationOut]
    next_cursor: str | None


class UnreadOut(StrictResponseModel):
    unread: int


class ReadAllIn(StrictRequestModel):
    up_to: UUID | None = None


class ReadAllOut(StrictResponseModel):
    updated: int


class EventPreferenceOut(StrictResponseModel):
    key: str
    label: str
    description: str
    channels: dict[str, bool]


class ChannelOut(StrictResponseModel):
    key: str
    label: str
    available: bool


class QuietHoursModel(StrictRequestModel):
    quiet_from: time | None = Field(default=None, alias="from")
    quiet_to: time | None = Field(default=None, alias="to")
    time_zone: Annotated[str, Field(min_length=1, max_length=64)]

    model_config = {"populate_by_name": True}


class QuietHoursOut(StrictResponseModel):
    quiet_from: time | None = Field(serialization_alias="from")
    quiet_to: time | None = Field(serialization_alias="to")
    time_zone: str


class PreferencesOut(StrictResponseModel):
    events: list[EventPreferenceOut]
    channels: list[ChannelOut]
    quiet_hours: QuietHoursOut


class PreferencesIn(StrictRequestModel):
    events: dict[str, dict[str, bool]] = Field(default_factory=dict)
    quiet_hours: QuietHoursModel | None = None


@dataclass(frozen=True)
class NotificationsRouterConfig:
    """Glue between the routes and one application. ``get_db`` is the
    application's FastAPI dependency for a request's ``AsyncSession`` (its
    statement timeout and test overrides apply); a route that changes
    something commits it."""

    notifier: Notifier
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    user_id: Callable[[Any], Any] = lambda user: user.id


def _not_found() -> HTTPException:
    return HTTPException(404, "No such notification")


def create_notifications_router(
    cfg: NotificationsRouterConfig, *, prefix: str = "/notifications"
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["notifications"])
    current_user = Depends(cfg.get_current_user)
    database = Depends(cfg.get_db)
    notifier = cfg.notifier

    async def preferences_of(session: AsyncSession, user_id: Any) -> dict[str, Any]:
        chosen = await notifier.preferences(session, user_id)
        quiet = await notifier.quiet_hours(session, user_id)
        return {
            "events": [
                {
                    "key": event.key,
                    "label": event.label,
                    "description": event.description,
                    "channels": {channel.value: on for channel, on in chosen[event.key].items()},
                }
                for event in notifier.events
            ],
            "channels": [
                {"key": channel.value, "label": CHANNEL_LABELS[channel], "available": channel in notifier.available}
                for channel in Channel
            ],
            "quiet_hours": {
                "quiet_from": quiet.quiet_from,
                "quiet_to": quiet.quiet_to,
                "time_zone": quiet.time_zone,
            },
        }

    @router.get("", response_model=NotificationPageOut)
    async def list_notifications(
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 20,
        user: Any = current_user,
        session: AsyncSession = database,
    ) -> dict[str, Any]:
        try:
            page = await notifier.page(session, cfg.user_id(user), cursor=cursor, limit=limit)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        return {
            "items": [NotificationOut.model_validate(row, from_attributes=True) for row in page.items],
            "next_cursor": page.next_cursor,
        }

    @router.get("/unread-count", response_model=UnreadOut)
    async def unread_count(
        user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, int]:
        return {"unread": await notifier.unread(session, cfg.user_id(user))}

    async def _mark(session: AsyncSession, id_: UUID, user: Any, *, read: bool) -> Response:
        if not await notifier.mark(session, cfg.user_id(user), id_, read=read):
            raise _not_found()
        await session.commit()
        return Response(status_code=204)

    @router.post("/{notification_id}/read", status_code=204, response_class=Response)
    async def mark_read(
        notification_id: UUID, user: Any = current_user, session: AsyncSession = database
    ) -> Response:
        return await _mark(session, notification_id, user, read=True)

    @router.post("/{notification_id}/unread", status_code=204, response_class=Response)
    async def mark_unread(
        notification_id: UUID, user: Any = current_user, session: AsyncSession = database
    ) -> Response:
        return await _mark(session, notification_id, user, read=False)

    @router.post("/read-all", response_model=ReadAllOut)
    async def read_all(
        payload: ReadAllIn, user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, int]:
        updated = await notifier.read_all(session, cfg.user_id(user), payload.up_to)
        await session.commit()
        return {"updated": updated}

    @router.get("/preferences", response_model=PreferencesOut)
    async def get_preferences(
        user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, Any]:
        return await preferences_of(session, cfg.user_id(user))

    @router.put("/preferences", response_model=PreferencesOut)
    async def put_preferences(
        payload: PreferencesIn, user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, Any]:
        choices: dict[str, dict[Channel, bool]] = {}
        for key, channels in payload.events.items():
            if key not in notifier.events:
                raise HTTPException(422, f"No notification event {key}")
            try:
                choices[key] = {Channel(name): on for name, on in channels.items()}
            except ValueError:
                raise HTTPException(422, "Unknown channel") from None
        quiet = payload.quiet_hours
        if quiet is not None:
            if (quiet.quiet_from is None) != (quiet.quiet_to is None):
                raise HTTPException(422, "Quiet hours need both a start and an end, or neither")
            try:
                iana_timezone(quiet.time_zone)
            except ValueError:
                raise HTTPException(422, "Unknown time zone") from None
        user_id = cfg.user_id(user)
        await notifier.set_preferences(session, user_id, choices)
        if quiet is not None:
            await notifier.set_quiet_hours(
                session, user_id, QuietHours(quiet.quiet_from, quiet.quiet_to, quiet.time_zone)
            )
        await session.commit()
        return await preferences_of(session, user_id)

    return router


__all__ = ["NotificationsRouterConfig", "create_notifications_router"]
