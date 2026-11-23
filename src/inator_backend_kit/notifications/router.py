"""HTTP routes of the bell and of Settings → Notifications, all for the
signed-in user: their inbox, its unread count, read state, and what they
are told about on which channel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from ..api_models import StrictResponseModel
from ..http_error_responses import application_error_responses
from ..rate_limit import SlidingWindowRateLimiter
from ..uow import close_clean_read_transaction
from ..validation import StrictRequestModel
from .errors import (
    NOTIFICATION_ERROR_CATALOG,
    NOTIFICATION_INVALID_CURSOR,
    NOTIFICATION_INVALID_QUIET_HOURS,
    NOTIFICATION_NOT_FOUND,
    NOTIFICATION_UNKNOWN_CHANNEL,
    NOTIFICATION_UNKNOWN_EVENT,
    NotificationErrorRoute,
)
from .ntfy import NtfySender
from .service import MAX_PAGE, Notifier, QuietHours


def _responses(*codes: str) -> dict[int | str, dict[str, Any]]:
    return application_error_responses(NOTIFICATION_ERROR_CATALOG, *codes)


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


class NtfyTopicOut(StrictResponseModel):
    """The caller's own topic: what they subscribe to in the ntfy app."""

    server: str
    topic: str
    subscribe_url: str


class PreferencesOut(StrictResponseModel):
    events: list[EventPreferenceOut]
    channels: list[ChannelOut]
    quiet_hours: QuietHoursOut
    ntfy: NtfyTopicOut | None


class NtfyTestOut(StrictResponseModel):
    sent: bool


class PreferencesIn(StrictRequestModel):
    events: dict[str, dict[str, bool]] = Field(default_factory=dict)
    quiet_hours: QuietHoursModel | None = None


@dataclass(frozen=True)
class NotificationsRouterConfig:
    """Glue between the routes and one application. ``get_db`` is the
    application's FastAPI dependency for a request's ``AsyncSession`` (its
    statement timeout and test overrides apply); a route that changes
    something commits it.

    With ``ntfy`` (the application's :class:`NtfySender`) the preferences
    show the caller their topic and ``POST {prefix}/ntfy/test`` publishes a
    test message to it, at most ``ntfy_test_rate_limit_per_minute`` a minute.
    """

    notifier: Notifier
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    user_id: Callable[[Any], Any] = lambda user: user.id
    ntfy: NtfySender | None = None
    ntfy_test_title: str = "ntfy is on"
    ntfy_test_body: str = "This topic will get your notifications."
    ntfy_test_rate_limit_per_minute: int = 6


def create_notifications_router(
    cfg: NotificationsRouterConfig, *, prefix: str = "/notifications"
) -> APIRouter:
    """Each route parses, makes one awaited call to the :class:`Notifier`
    (whose commands own their transaction) and answers. Refusals are
    :class:`NotificationError` codes, rendered by the routes themselves."""

    router = APIRouter(prefix=prefix, tags=["notifications"], route_class=NotificationErrorRoute)
    current_user = Depends(cfg.get_current_user)
    database = Depends(cfg.get_db)
    notifier = cfg.notifier
    ntfy_config = cfg.ntfy.config if cfg.ntfy is not None else None

    @router.get("", response_model=NotificationPageOut, responses=_responses(NOTIFICATION_INVALID_CURSOR))
    async def list_notifications(
        cursor: Annotated[str | None, Query(max_length=200)] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = 20,
        user: Any = current_user,
        session: AsyncSession = database,
    ) -> dict[str, Any]:
        page = await notifier.page(session, cfg.user_id(user), cursor=cursor, limit=limit)
        return {
            "items": [NotificationOut.model_validate(row, from_attributes=True) for row in page.items],
            "next_cursor": page.next_cursor,
        }

    @router.get("/unread-count", response_model=UnreadOut)
    async def unread_count(
        user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, int]:
        return {"unread": await notifier.unread(session, cfg.user_id(user))}

    @router.post(
        "/{notification_id}/read",
        status_code=204,
        response_class=Response,
        responses=_responses(NOTIFICATION_NOT_FOUND),
    )
    async def mark_read(
        notification_id: UUID, user: Any = current_user, session: AsyncSession = database
    ) -> Response:
        await notifier.set_read(session, cfg.user_id(user), notification_id, read=True)
        return Response(status_code=204)

    @router.post(
        "/{notification_id}/unread",
        status_code=204,
        response_class=Response,
        responses=_responses(NOTIFICATION_NOT_FOUND),
    )
    async def mark_unread(
        notification_id: UUID, user: Any = current_user, session: AsyncSession = database
    ) -> Response:
        await notifier.set_read(session, cfg.user_id(user), notification_id, read=False)
        return Response(status_code=204)

    @router.post("/read-all", response_model=ReadAllOut)
    async def read_all(
        payload: ReadAllIn, user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, int]:
        return {"updated": await notifier.mark_all_read(session, cfg.user_id(user), payload.up_to)}

    @router.get("/preferences", response_model=PreferencesOut)
    async def get_preferences(
        user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, Any]:
        return await notifier.preferences_view(session, cfg.user_id(user), ntfy=ntfy_config)

    @router.put(
        "/preferences",
        response_model=PreferencesOut,
        responses=_responses(
            NOTIFICATION_UNKNOWN_EVENT, NOTIFICATION_UNKNOWN_CHANNEL, NOTIFICATION_INVALID_QUIET_HOURS
        ),
    )
    async def put_preferences(
        payload: PreferencesIn, user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, Any]:
        quiet = payload.quiet_hours
        return await notifier.save_preferences(
            session,
            cfg.user_id(user),
            payload.events,
            QuietHours(quiet.quiet_from, quiet.quiet_to, quiet.time_zone) if quiet is not None else None,
            ntfy=ntfy_config,
        )

    ntfy = cfg.ntfy
    if ntfy is not None:
        limiter = SlidingWindowRateLimiter(
            limit=cfg.ntfy_test_rate_limit_per_minute,
            detail="Too many test messages; retry after the Retry-After delay",
        )

        @router.post("/ntfy/test", response_model=NtfyTestOut, dependencies=[Depends(limiter)])
        async def ntfy_test(user: Any = current_user, session: AsyncSession = database) -> dict[str, bool]:
            user_id = cfg.user_id(user)
            # Up to the sender's timeout on the ntfy server: not inside the
            # read transaction signing in opened, nor holding its connection.
            await close_clean_read_transaction(session)
            result = await ntfy.send(user_id, cfg.ntfy_test_title, cfg.ntfy_test_body)
            return {"sent": result.status == "sent"}

    return router


__all__ = ["NotificationsRouterConfig", "create_notifications_router"]
