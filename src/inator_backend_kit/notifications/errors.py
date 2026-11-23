"""The notification routes' refusals and their HTTP catalog.

Every refusal is a :class:`NotificationError`. The routes of
``create_notifications_router`` render them with
:data:`NOTIFICATION_ERROR_CATALOG` themselves (:class:`NotificationErrorRoute`),
so an application needs no entry for them in its own catalog.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping
from types import MappingProxyType
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from ..errors import ApplicationError, ErrorKind, InvalidInputError, NotFoundError
from ..http_errors import (
    ApplicationErrorHttpSpec,
    application_error_http_spec,
    make_application_error_handler,
)

NOTIFICATION_NOT_FOUND = "notification.not_found"
NOTIFICATION_UNKNOWN_EVENT = "notification.unknown_event"
NOTIFICATION_UNKNOWN_CHANNEL = "notification.unknown_channel"
NOTIFICATION_INVALID_QUIET_HOURS = "notification.invalid_quiet_hours"
NOTIFICATION_INVALID_CURSOR = "notification.invalid_cursor"


class NotificationError(ApplicationError):
    """Base of the notification routes' refusals."""


class NotificationNotFound(NotificationError, NotFoundError):
    """No such notification, or another account's (they look the same)."""

    def __init__(self) -> None:
        super().__init__(NOTIFICATION_NOT_FOUND, "No such notification")


class UnknownEvent(NotificationError, InvalidInputError):
    def __init__(self, event: str) -> None:
        super().__init__(
            NOTIFICATION_UNKNOWN_EVENT,
            "No notification event is declared under this key",
            params={"event": event[:64]},
        )


class UnknownChannel(NotificationError, InvalidInputError):
    def __init__(self, channel: str) -> None:
        super().__init__(
            NOTIFICATION_UNKNOWN_CHANNEL,
            "No such notification channel",
            params={"channel": channel[:16]},
        )


class InvalidQuietHours(NotificationError, InvalidInputError):
    def __init__(self, message: str) -> None:
        super().__init__(NOTIFICATION_INVALID_QUIET_HOURS, message)


class InvalidCursor(NotificationError, InvalidInputError):
    def __init__(self) -> None:
        super().__init__(NOTIFICATION_INVALID_CURSOR, "The cursor is not one this list gave out")


NOTIFICATION_ERROR_CATALOG: Mapping[str, ApplicationErrorHttpSpec] = MappingProxyType(
    {
        NOTIFICATION_NOT_FOUND: application_error_http_spec(ErrorKind.NOT_FOUND),
        NOTIFICATION_UNKNOWN_EVENT: application_error_http_spec(ErrorKind.INVALID_INPUT),
        NOTIFICATION_UNKNOWN_CHANNEL: application_error_http_spec(ErrorKind.INVALID_INPUT),
        NOTIFICATION_INVALID_QUIET_HOURS: application_error_http_spec(ErrorKind.INVALID_INPUT),
        NOTIFICATION_INVALID_CURSOR: application_error_http_spec(ErrorKind.INVALID_INPUT),
    }
)
"""Every code the notification routes raise; the routes render it themselves."""

_render = make_application_error_handler(catalog=NOTIFICATION_ERROR_CATALOG)


class NotificationErrorRoute(APIRoute):
    """A route that answers a :class:`NotificationError` from its catalog,
    wherever the router is mounted."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except NotificationError as error:
                return await _render(request, error)

        return handle


__all__ = [
    "NOTIFICATION_ERROR_CATALOG",
    "NOTIFICATION_INVALID_CURSOR",
    "NOTIFICATION_INVALID_QUIET_HOURS",
    "NOTIFICATION_NOT_FOUND",
    "NOTIFICATION_UNKNOWN_CHANNEL",
    "NOTIFICATION_UNKNOWN_EVENT",
    "InvalidCursor",
    "InvalidQuietHours",
    "NotificationError",
    "NotificationErrorRoute",
    "NotificationNotFound",
    "UnknownChannel",
    "UnknownEvent",
]
