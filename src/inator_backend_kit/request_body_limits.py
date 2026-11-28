"""Request-body admission limits that run before the body is parsed.

FastAPI reads and parses a request body before any route dependency runs, so
without a cap an anonymous client can make the process buffer an arbitrarily
large body before authentication gets the chance to refuse it.  This module
caps every body at the ASGI boundary instead, with a pure ASGI middleware that
wraps ``receive``:

* a declared ``Content-Length`` above the cap is refused with 413 before a
  single body byte is read;
* otherwise streamed bytes are counted, so a chunked body is stopped as soon
  as it passes the cap;
* a body that stops arriving, or arrives slower than a minimum average
  rate, is refused with 408.

A route that parses a multipart form itself reads it with
:func:`read_multipart_form`, which keeps those refusals instead of taking
them for a malformed form.

The cap is decided on the first ``receive`` call.  By then the router has
chosen the endpoint and recorded it in the standard ``scope["endpoint"]`` key,
but FastAPI has not read the body or run a dependency yet.  Endpoints marked
with :func:`request_body_limit` get their own cap; every other request,
including one read by middleware before routing, gets
:attr:`RequestBodyLimits.default_max_bytes`.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

import anyio
from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


MiB = 1024 * 1024
DEFAULT_REQUEST_BODY_MAX_BYTES = MiB
DEFAULT_REQUEST_BODY_IDLE_TIMEOUT_SECONDS = 30.0
# 32 kbit/s: slower than a poor mobile uplink, so a real upload finishes, and
# a body dripped just inside the idle timeout still ends.
DEFAULT_REQUEST_BODY_MIN_BYTES_PER_SECOND = 4096.0

REQUEST_BODY_TOO_LARGE = "request_body_too_large"
REQUEST_BODY_TIMEOUT = "request_body_timeout"
INVALID_CONTENT_LENGTH = "invalid_content_length"

# The body is left unread, so the connection cannot be reused for the next
# request on HTTP/1.1.
_CLOSE_HEADERS = {"Connection": "close"}


def _validate_max_bytes(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer number of bytes")
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


def _validate_seconds(value: object, *, name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number of seconds or None")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite")


@dataclass(frozen=True, slots=True)
class RequestBodyLimits:
    """Application-wide request-body admission policy.

    ``default_max_bytes`` applies to every route without a
    :func:`request_body_limit` marker.  ``idle_timeout_seconds`` bounds each
    wait for the next body chunk; ``total_timeout_seconds`` bounds the whole
    body read, measured from the start of the request, so it also counts the
    handler's own work.  Once a bound is spent, one more receive is tried
    without waiting: it reads what the server has already buffered (up to
    its flow-control window), not a larger body still in the socket; an
    empty end of the body that follows as its own message is read too.
    ``min_bytes_per_second`` bounds the body read from the handler's first
    read, by the size the body may have: the idle timeout (30 s when it is
    disabled) plus that size at this rate (see :meth:`body_read_seconds`), so
    a body dripped just inside the idle timeout, or at the pace of the
    handler's own work per chunk, cannot hold its connection without end, and
    a route that raises its cap gets the time to receive it.  A handler that
    works before its first read is not charged for it; one that is slow per
    chunk raises its cap or passes ``None``.  The size is the declared ``Content-Length``, else the
    route's cap.  Each bound can be ``None`` to disable it.  None applies
    once the body is complete, so slow handlers and streaming responses are
    unaffected.
    """

    default_max_bytes: int = DEFAULT_REQUEST_BODY_MAX_BYTES
    idle_timeout_seconds: float | None = DEFAULT_REQUEST_BODY_IDLE_TIMEOUT_SECONDS
    total_timeout_seconds: float | None = None
    min_bytes_per_second: float | None = DEFAULT_REQUEST_BODY_MIN_BYTES_PER_SECOND

    def __post_init__(self) -> None:
        _validate_max_bytes(self.default_max_bytes, name="default_max_bytes")
        _validate_seconds(self.idle_timeout_seconds, name="idle_timeout_seconds")
        _validate_seconds(self.total_timeout_seconds, name="total_timeout_seconds")
        _validate_seconds(self.min_bytes_per_second, name="min_bytes_per_second")

    def body_read_seconds(self, body_bytes: int) -> float | None:
        """How long reading a body of up to ``body_bytes`` may take, from
        the handler's first read; ``None`` without ``min_bytes_per_second``."""

        if self.min_bytes_per_second is None:
            return None
        # The idle timeout is the pause a client may take before its first
        # byte; with none, the default one.
        pause = (
            DEFAULT_REQUEST_BODY_IDLE_TIMEOUT_SECONDS
            if self.idle_timeout_seconds is None
            else self.idle_timeout_seconds
        )
        return pause + body_bytes / self.min_bytes_per_second


_Endpoint = TypeVar("_Endpoint", bound=Callable[..., Any])
_ENDPOINT_LIMIT_ATTRIBUTE = "__inator_request_body_max_bytes__"


def request_body_limit(max_bytes: int) -> Callable[[_Endpoint], _Endpoint]:
    """Give one endpoint its own body cap, larger or smaller than the default.

    Decorate the endpoint function; the order relative to ``@router.post``
    does not matter because the function is returned unchanged::

        @router.post("/bulk-import")
        @request_body_limit(32 * MiB)
        async def bulk_import(...): ...
    """

    validated = _validate_max_bytes(max_bytes, name="max_bytes")

    def mark(endpoint: _Endpoint) -> _Endpoint:
        setattr(endpoint, _ENDPOINT_LIMIT_ATTRIBUTE, validated)
        return endpoint

    return mark


def _endpoint_limit(scope: Scope) -> int | None:
    return getattr(scope.get("endpoint"), _ENDPOINT_LIMIT_ATTRIBUTE, None)


def _declared_content_length(scope: Scope) -> int | None:
    values = {
        value.strip()
        for name, value in scope.get("headers", ())
        if name.lower() == b"content-length"
    }
    if not values:
        return None
    if len(values) != 1:
        raise ValueError("Conflicting Content-Length headers")
    (value,) = values
    if not value.isdigit():
        raise ValueError("Invalid Content-Length header")
    return int(value)


def _detail(code: str, message: str, **params: Any) -> dict[str, Any]:
    detail: dict[str, Any] = {"code": code, "message": message}
    if params:
        detail["params"] = params
    return detail


def _too_large_detail(max_bytes: int) -> dict[str, Any]:
    return _detail(
        REQUEST_BODY_TOO_LARGE,
        "Request body is too large",
        max_bytes=max_bytes,
    )


class RequestBodyRejected(HTTPException):
    """Raised from ``receive`` when a streamed body breaks its admission limit.

    It is an ``HTTPException`` so FastAPI re-raises it from body parsing
    instead of turning it into a generic 400, and the application's own
    ``HTTPException`` handler renders it.
    """

    def __init__(self, status_code: int, detail: dict[str, Any]) -> None:
        super().__init__(
            status_code=status_code,
            detail=detail,
            headers=dict(_CLOSE_HEADERS),
        )


class _LimitedReceive:
    def __init__(
        self,
        receive: Receive,
        *,
        scope: Scope,
        default_max_bytes: int,
        declared_length: int | None,
        limits: RequestBodyLimits,
        deadline: float | None,
    ) -> None:
        self._receive = receive
        self._scope = scope
        self._default_max_bytes = default_max_bytes
        self._declared_length = declared_length
        self._limits = limits
        self._idle_timeout = limits.idle_timeout_seconds
        self._deadline = deadline
        # The rate bound, set on the first read.
        self._read_deadline: float | None = None
        self._spent_receive_tried = False
        self._max_bytes: int | None = None
        self._received = 0
        self._body_complete = False

    async def __call__(self) -> Message:
        if self._body_complete:
            # Later calls only wait for ``http.disconnect`` (for example a
            # streaming response listening for the client going away).
            return await self._receive()

        max_bytes = self._max_bytes
        if max_bytes is None:
            # Decided once, on the first read: routing has recorded the
            # endpoint by now, and nothing has been read from the client.
            endpoint_limit = _endpoint_limit(self._scope)
            max_bytes = self._max_bytes = (
                self._default_max_bytes if endpoint_limit is None else endpoint_limit
            )
            if self._declared_length is not None and self._declared_length > max_bytes:
                self._body_complete = True
                raise RequestBodyRejected(413, _too_large_detail(max_bytes))
            allowed = self._limits.body_read_seconds(
                max_bytes if self._declared_length is None else self._declared_length
            )
            if allowed is not None:
                self._read_deadline = anyio.current_time() + allowed

        message = await self._receive_within_timeout()
        if message["type"] != "http.request":
            self._body_complete = True
            return message
        self._received += len(message.get("body", b""))
        if self._received > max_bytes:
            self._body_complete = True
            raise RequestBodyRejected(413, _too_large_detail(max_bytes))
        if not message.get("more_body", False):
            self._body_complete = True
        return message

    async def _receive_within_timeout(self) -> Message:
        now = anyio.current_time()
        bounds = [
            bound
            for bound in (
                self._idle_timeout,
                None if self._deadline is None else self._deadline - now,
                None if self._read_deadline is None else self._read_deadline - now,
            )
            if bound is not None
        ]
        if not bounds:
            return await self._receive()
        # A spent bound still gets one receive that does not wait: what the
        # server already buffered while the handler was busy is read.  Only
        # one, or a client dripping at the handler's pace would always have
        # its next chunk ready.
        timeout = min(bounds)
        message: Message | None = None
        if timeout > 0 or not self._spent_receive_tried:
            self._spent_receive_tried = timeout <= 0
            with anyio.move_on_after(max(timeout, 0)):
                message = await self._receive()
        else:
            # The end of a buffered body can follow its bytes as a message
            # of its own (httpx's in-process transport sends one).  It
            # carries nothing, so it is read without waiting as well; any
            # further bytes are refused.
            with anyio.move_on_after(0):
                message = await self._receive()
            if message is not None and (
                message["type"] != "http.request"
                or message.get("body", b"")
                or message.get("more_body", False)
            ):
                message = None
        if message is None:
            self._body_complete = True
            raise RequestBodyRejected(
                408,
                _detail(REQUEST_BODY_TIMEOUT, "Request body was not received in time"),
            )
        return message


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing :class:`RequestBodyLimits`."""

    def __init__(self, app: ASGIApp, *, limits: RequestBodyLimits) -> None:
        self.app = app
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        try:
            declared_length = _declared_content_length(scope)
        except ValueError as error:
            await self._reject(
                scope,
                receive,
                send,
                400,
                _detail(INVALID_CONTENT_LENGTH, str(error)),
            )
            return

        total = self.limits.total_timeout_seconds
        limited_receive = _LimitedReceive(
            receive,
            scope=scope,
            default_max_bytes=self.limits.default_max_bytes,
            declared_length=declared_length,
            limits=self.limits,
            deadline=None if total is None else anyio.current_time() + total,
        )
        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except RequestBodyRejected as rejection:
            # Normally the application's exception middleware renders the
            # rejection.  This covers reads outside it, such as a body read
            # by middleware installed inside this one.
            if response_started:
                raise
            await self._reject(
                scope, receive, send, rejection.status_code, rejection.detail
            )

    @staticmethod
    async def _reject(
        scope: Scope,
        receive: Receive,
        send: Send,
        status_code: int,
        detail: Any,
    ) -> None:
        response = JSONResponse(
            {"detail": detail},
            status_code=status_code,
            headers=_CLOSE_HEADERS,
        )
        await response(scope, receive, send)


def install_request_body_limits(
    app: FastAPI,
    limits: RequestBodyLimits | None = None,
) -> RequestBodyLimits:
    """Cap every request body of ``app`` before it is parsed.

    Middleware added later runs first, so install this before any middleware
    that reads the body.  ``setup_inator_app(request_body_limits=...)``
    installs it inside CORS and delivery hardening, so refusals still carry
    their headers.
    """

    resolved = RequestBodyLimits() if limits is None else limits
    if not isinstance(resolved, RequestBodyLimits):
        raise TypeError("limits must be a RequestBodyLimits instance")
    app.add_middleware(RequestBodyLimitMiddleware, limits=resolved)
    return resolved


async def read_multipart_form(
    request: Request,
    *,
    malformed: Callable[[], BaseException],
    not_multipart: Callable[[], BaseException] | None = None,
    max_files: int = 1000,
    max_fields: int = 1000,
    max_part_size: int = MiB,
) -> FormData:
    """Parse a ``multipart/form-data`` body within the route's body limit.

    The body is read through the request-body limit, so one over the route's
    cap is refused with 413 ``request_body_too_large`` (and a stalled one with
    408) in the kit's shape. Starlette's ``HTTPException`` from a broken form
    is a base class of :class:`RequestBodyRejected`, so a route that catches
    it would turn the 413 into its own "malformed form" answer; this reader
    lets the rejection through and raises ``malformed()`` only for a form
    that really is malformed, or past ``max_files`` / ``max_fields`` /
    ``max_part_size``. A body that is not ``multipart/form-data`` raises
    ``not_multipart()``, or ``malformed()`` when that is not given. The
    caller closes the form (``await form.close()``) when done with its files.

    Parsing needs ``python-multipart``: the ``photos`` extra brings it, an
    application without that extra declares it as its own dependency.
    """

    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise (not_multipart or malformed)()
    try:
        return await request.form(
            max_files=max_files, max_fields=max_fields, max_part_size=max_part_size
        )
    except RequestBodyRejected:
        raise
    except (StarletteHTTPException, MultiPartException) as error:
        raise malformed() from error
