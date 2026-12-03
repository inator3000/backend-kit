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
from pydantic import Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from ..api_models import StrictResponseModel
from ..http_error_responses import application_error_responses
from ..rate_limit import SlidingWindowRateLimiter
from ..validation import StrictRequestModel
from .errors import (
    NOTIFICATION_DAILY_UNAVAILABLE,
    NOTIFICATION_ERROR_CATALOG,
    NOTIFICATION_INVALID_CURSOR,
    NOTIFICATION_INVALID_NTFY,
    NOTIFICATION_INVALID_QUIET_HOURS,
    NOTIFICATION_NOT_FOUND,
    NOTIFICATION_NTFY_NOT_SET,
    NOTIFICATION_UNKNOWN_CHANNEL,
    NOTIFICATION_UNKNOWN_EVENT,
    NotificationErrorRoute,
)
from .ntfy import MAX_NTFY_TOKEN_LENGTH, MAX_NTFY_URL_LENGTH, NtfySender
from .service import KEEP, MAX_PAGE, Notifier, NtfyUpdate, QuietHours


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
    withdrawn_at: datetime | None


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
    """``active_until``: when the window push and ntfy wait in now ends
    (None: not in one); ``next_start``: when the next one begins (None: no
    window). UTC instants, by the rule the deliveries are held by."""

    quiet_from: time | None = Field(serialization_alias="from")
    quiet_to: time | None = Field(serialization_alias="to")
    time_zone: str
    active_until: datetime | None = None
    next_start: datetime | None = None


class DailyOut(StrictResponseModel):
    """The time of the day's notices and the zone it is on (the account's
    Preferences zone; read-only here, Preferences changes it)."""

    send_at: time
    time_zone: str


class DailyIn(StrictRequestModel):
    """``send_at``: the local time of the day's notices, on the account's
    Preferences zone's clock; seconds are dropped."""

    send_at: time

    @field_validator("send_at")
    @classmethod
    def _whole_minutes(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("a local time, without an offset")
        return value.replace(second=0, microsecond=0)


class NtfySettingsOut(StrictResponseModel):
    """The caller's topic URL (None: no ntfy for them) and whether an access
    token is set. The token itself is never answered."""

    url: str | None
    token_set: bool


class PreferencesOut(StrictResponseModel):
    events: list[EventPreferenceOut]
    channels: list[ChannelOut]
    quiet_hours: QuietHoursOut
    ntfy: NtfySettingsOut | None
    # None: the application sends no daily notices.
    daily: DailyOut | None = None


class NtfyTestOut(StrictResponseModel):
    sent: bool
    error: str | None


class NtfyIn(StrictRequestModel):
    """``url``: the topic URL, None or empty to turn ntfy off. ``token``:
    None or empty removes it. Either left out keeps what is saved."""

    url: str | None = Field(default=None, max_length=MAX_NTFY_URL_LENGTH + 64)
    token: str | None = Field(default=None, max_length=MAX_NTFY_TOKEN_LENGTH)


class PreferencesIn(StrictRequestModel):
    events: dict[str, dict[str, bool]] = Field(default_factory=dict)
    quiet_hours: QuietHoursModel | None = None
    ntfy: NtfyIn | None = None
    daily: DailyIn | None = None


@dataclass(frozen=True)
class NotificationsRouterConfig:
    """Glue between the routes and one application. ``get_db`` is the
    application's FastAPI dependency for a request's ``AsyncSession`` (its
    statement timeout and test overrides apply); a route that changes
    something commits it.

    With ``ntfy`` (the application's :class:`NtfySender`) each user sets their
    own topic URL and access token in the preferences, and
    ``POST {prefix}/ntfy/test`` publishes a test message to the saved topic,
    at most ``ntfy_test_rate_limit_per_minute`` a minute.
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
    ntfy = cfg.ntfy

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
        return await notifier.preferences_view(session, cfg.user_id(user), ntfy=ntfy)

    @router.put(
        "/preferences",
        response_model=PreferencesOut,
        responses=_responses(
            NOTIFICATION_UNKNOWN_EVENT,
            NOTIFICATION_UNKNOWN_CHANNEL,
            NOTIFICATION_INVALID_QUIET_HOURS,
            NOTIFICATION_INVALID_NTFY,
            NOTIFICATION_DAILY_UNAVAILABLE,
        ),
    )
    async def put_preferences(
        payload: PreferencesIn, user: Any = current_user, session: AsyncSession = database
    ) -> dict[str, Any]:
        quiet = payload.quiet_hours
        given = payload.ntfy
        return await notifier.save_preferences(
            session,
            cfg.user_id(user),
            payload.events,
            QuietHours(quiet.quiet_from, quiet.quiet_to, quiet.time_zone) if quiet is not None else None,
            ntfy=ntfy,
            ntfy_update=(
                NtfyUpdate(
                    given.url if "url" in given.model_fields_set else KEEP,
                    given.token if "token" in given.model_fields_set else KEEP,
                )
                if given is not None
                else None
            ),
            daily_send_at=payload.daily.send_at if payload.daily is not None else None,
        )

    if ntfy is not None:
        limiter = SlidingWindowRateLimiter(
            limit=cfg.ntfy_test_rate_limit_per_minute,
            detail="Too many test messages; retry after the Retry-After delay",
        )

        @router.post(
            "/ntfy/test",
            response_model=NtfyTestOut,
            dependencies=[Depends(limiter)],
            responses=_responses(NOTIFICATION_NTFY_NOT_SET),
        )
        async def ntfy_test(user: Any = current_user, session: AsyncSession = database) -> dict[str, Any]:
            result = await notifier.send_ntfy_test(
                session, cfg.user_id(user), ntfy, cfg.ntfy_test_title, cfg.ntfy_test_body
            )
            sent = result.status == "sent"
            return {"sent": sent, "error": None if sent else result.error}

    return router


__all__ = ["NotificationsRouterConfig", "create_notifications_router"]
