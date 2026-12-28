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
  rate, is refused with 408;
* the bodies in flight share a budget, one for the bytes held and one for the
  JSON parsed out of them: a large body waits for its turn and is refused with
  503 when none comes. Small bodies never wait.

A route that parses a multipart form itself reads it with
:func:`read_multipart_form`, which keeps those refusals instead of taking
them for a malformed form. A route that writes a large body to disk as it
arrives reads it with :func:`stream_request_body`, and then takes part in the
budget only with what it keeps in memory.

The cap is decided on the first ``receive`` call.  By then the router has
chosen the endpoint and recorded it in the standard ``scope["endpoint"]`` key,
but FastAPI has not read the body or run a dependency yet.  Endpoints marked
with :func:`request_body_limit` get their own cap; every other request,
including one read by middleware before routing, gets
:attr:`RequestBodyLimits.default_max_bytes`.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

import anyio
from fastapi import FastAPI, HTTPException, Request
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ._body_memory import SharePool, json_value_bound, parsed_json_bytes


MiB = 1024 * 1024
DEFAULT_REQUEST_BODY_MAX_BYTES = MiB
DEFAULT_REQUEST_BODY_IDLE_TIMEOUT_SECONDS = 30.0
# 32 kbit/s: slower than a poor mobile uplink, so a real upload finishes, and
# a body dripped just inside the idle timeout still ends.
DEFAULT_REQUEST_BODY_MIN_BYTES_PER_SECOND = 4096.0
# Together they leave an application of 250 MiB room in a 1 GiB container.
DEFAULT_REQUEST_BODY_MAX_HELD_BYTES = 128 * MiB
DEFAULT_REQUEST_BODY_MAX_PARSED_BYTES = 128 * MiB
DEFAULT_REQUEST_BODY_WAIT_SECONDS = 30.0
# What a route that collects a mebibyte before each write to disk keeps at its
# peak: the pieces, the last one over the mark, and their joined copy.
DEFAULT_STREAMED_BODY_HELD_BYTES = 4 * MiB

# A body takes a share of the budgets only past these, so a sign-in or a saved
# form never waits for an upload or an import. The first is what the server
# buffers for a connection anyway; the second is some 60 KB of text, or 2,000
# short values.
_UNSHARED_BODY_BYTES = 64 * 1024
_UNSHARED_PARSED_BYTES = 256 * 1024
# While another body waits for room, one that holds some has to keep arriving
# at this rate (0.5 Mbit/s), give or take a pause. Otherwise a client could
# fill the budget with bodies it never finishes, at no cost to itself.
_CONTESTED_BYTES_PER_SECOND = 64 * 1024
_CONTESTED_PAUSE_SECONDS = 5.0
_CONTESTED_CHECK_SECONDS = 1.0

REQUEST_BODY_TOO_LARGE = "request_body_too_large"
REQUEST_BODY_TIMEOUT = "request_body_timeout"
INVALID_CONTENT_LENGTH = "invalid_content_length"
REQUEST_CAPACITY_BUSY = "request_capacity_busy"

# The body is left unread, so the connection cannot be reused for the next
# request on HTTP/1.1.
_CLOSE_HEADERS = {"Connection": "close"}
_BUSY_HEADERS = {**_CLOSE_HEADERS, "Retry-After": "5"}

_BODY_READING_KEY = "inator_backend_kit.body_reading"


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

    ``max_held_bytes`` bounds the body bytes all requests hold together, from
    their arrival until the request ends; ``max_parsed_bytes`` bounds the
    memory the JSON bodies being handled are parsed into, estimated from the
    bytes that really arrived.  A body that finds no room waits, in order of
    arrival, up to ``wait_seconds``, and is then refused with 503
    ``request_capacity_busy``.  The first 64 KiB of a body, and JSON that
    parses into less than 256 KiB, are not counted and never wait.  A body
    larger than a whole budget still gets through, alone.  A body that holds
    room while others wait for it and has stopped arriving, or arrives slower
    than 64 KiB/s, is refused with 408.  Each budget can be
    ``None`` to disable it.
    """

    default_max_bytes: int = DEFAULT_REQUEST_BODY_MAX_BYTES
    idle_timeout_seconds: float | None = DEFAULT_REQUEST_BODY_IDLE_TIMEOUT_SECONDS
    total_timeout_seconds: float | None = None
    min_bytes_per_second: float | None = DEFAULT_REQUEST_BODY_MIN_BYTES_PER_SECOND
    max_held_bytes: int | None = DEFAULT_REQUEST_BODY_MAX_HELD_BYTES
    max_parsed_bytes: int | None = DEFAULT_REQUEST_BODY_MAX_PARSED_BYTES
    wait_seconds: float = DEFAULT_REQUEST_BODY_WAIT_SECONDS

    def __post_init__(self) -> None:
        _validate_max_bytes(self.default_max_bytes, name="default_max_bytes")
        _validate_seconds(self.idle_timeout_seconds, name="idle_timeout_seconds")
        _validate_seconds(self.total_timeout_seconds, name="total_timeout_seconds")
        _validate_seconds(self.min_bytes_per_second, name="min_bytes_per_second")
        if self.max_held_bytes is not None:
            _validate_max_bytes(self.max_held_bytes, name="max_held_bytes")
        if self.max_parsed_bytes is not None:
            _validate_max_bytes(self.max_parsed_bytes, name="max_parsed_bytes")
        if self.wait_seconds is None:
            raise TypeError("wait_seconds must be a number of seconds")
        _validate_seconds(self.wait_seconds, name="wait_seconds")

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
            headers=dict(_BUSY_HEADERS if status_code == 503 else _CLOSE_HEADERS),
        )


@dataclass(slots=True)
class _BodyReading:
    """How the body of one request is read, kept in its ASGI scope."""

    started: bool = False
    # Set by a route that streams its body: the most it keeps in memory.
    held_bytes: int | None = None


class _BodyMemory:
    """The two budgets of one application (see :class:`RequestBodyLimits`)."""

    def __init__(self, limits: RequestBodyLimits) -> None:
        self.wait_seconds = limits.wait_seconds
        self.held = (
            None if limits.max_held_bytes is None else SharePool(limits.max_held_bytes)
        )
        self.parsed = (
            None
            if limits.max_parsed_bytes is None
            else SharePool(limits.max_parsed_bytes)
        )


def _is_multipart(scope: Scope) -> bool:
    """A form with files is read piece by piece, never parsed into values.

    Judged by the first Content-Type, the one FastAPI reads.
    """

    for name, value in scope.get("headers", ()):
        if name.lower() == b"content-type":
            return value.strip().lower().startswith(b"multipart/")
    return False


def _too_slow() -> RequestBodyRejected:
    return RequestBodyRejected(
        408,
        _detail(REQUEST_BODY_TIMEOUT, "Request body was not received in time"),
    )


def _busy() -> RequestBodyRejected:
    return RequestBodyRejected(
        503,
        _detail(
            REQUEST_CAPACITY_BUSY,
            "The server is busy with other large requests. Try again shortly.",
        ),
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
        memory: _BodyMemory,
    ) -> None:
        self._memory = memory
        self._parsed_pool = None if _is_multipart(scope) else memory.parsed
        # Shared with a second middleware around a mounted application.
        self._reading: _BodyReading = scope.setdefault(
            _BODY_READING_KEY, _BodyReading()
        )
        self._values = 0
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
        self._reserved = False
        self._share = 0
        # Seconds this client may still pause while others wait for the room
        # it holds: spent by waiting for it, earned by what it sends.
        self._pause_left = _CONTESTED_PAUSE_SECONDS
        self._body_complete = False
        self._holds_parsed = False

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
            self._reading.started = True
            if self._reading.held_bytes is not None:
                # The route gets it in pieces; nothing parses the whole.
                self._parsed_pool = None

        message = await self._receive_within_timeout()
        if message["type"] != "http.request":
            self._body_complete = True
            return message
        self._received += len(message.get("body", b""))
        if self._received > max_bytes:
            self._body_complete = True
            raise RequestBodyRejected(413, _too_large_detail(max_bytes))
        await self._hold(max_bytes)
        if self._reserved and self._memory.held is not None:
            arrived = self._share_of(self._received)
            if arrived > self._share or not message.get("more_body", False):
                self._share = arrived
                self._memory.held.resize(self, arrived)
        if self._parsed_pool is not None:
            self._values += json_value_bound(message.get("body", b""))
        if not message.get("more_body", False):
            self._body_complete = True
            if self._parsed_pool is not None:
                return await self._admit_parsing(self._parsed_pool, message)
        return message

    @property
    def holds_parsed(self) -> bool:
        """Whether this request's body took a share of the parsed budget."""

        return self._holds_parsed

    def release_parsed(self) -> None:
        if self._memory.parsed is not None:
            self._memory.parsed.release(self)
        self._holds_parsed = False

    def release(self) -> None:
        self.release_parsed()
        if self._memory.held is not None:
            self._memory.held.release(self)

    def _share_of(self, body_bytes: int) -> int:
        """What a body of this size counts for in the budget of held bytes."""

        share = body_bytes - _UNSHARED_BODY_BYTES
        held = self._reading.held_bytes
        return share if held is None else min(share, held)

    async def _hold(self, max_bytes: int) -> None:
        """Reserve room for the whole body once it passes what is free; the
        client is not read further until there is some. All at once, so bodies
        that each arrived in part never wait for one another."""

        pool = self._memory.held
        if pool is None or self._reserved or self._received <= _UNSHARED_BODY_BYTES:
            return
        self._reserved = True
        # What a client declares is only the first guess; `__call__` corrects
        # the share to the bytes that arrive.
        expected = max_bytes if self._declared_length is None else self._declared_length
        self._share = self._share_of(max(expected, self._received))
        started = anyio.current_time()
        if not await pool.acquire(self, self._share, timeout=self._memory.wait_seconds):
            self._body_complete = True
            raise _busy()
        if self._read_deadline is not None:
            # The client was made to wait; that is not its slowness.
            self._read_deadline += anyio.current_time() - started

    async def _admit_parsing(self, pool: SharePool, last: Message) -> Message:
        """Hand over the end of the body, after which it is parsed, once there
        is room for what it is parsed into."""

        cost = parsed_json_bytes(self._received, self._values)
        if cost <= _UNSHARED_PARSED_BYTES:
            return last
        admitted = False
        gone: Message | None = None

        async def wait_for_share() -> None:
            nonlocal admitted
            admitted = await pool.acquire(self, cost, timeout=self._memory.wait_seconds)
            group.cancel_scope.cancel()

        async def watch_client() -> None:
            nonlocal gone
            # The body is complete, so all that can still come is the end of
            # the connection.
            message = await self._receive()
            if message["type"] == "http.disconnect":
                gone = message
                group.cancel_scope.cancel()

        async with anyio.create_task_group() as group:
            group.start_soon(wait_for_share)
            group.start_soon(watch_client)
        if admitted:
            self._holds_parsed = True
            return last
        if gone is not None:
            return gone
        raise _busy()

    async def _receive_unless_in_the_way(self) -> Message:
        """Receive, but give up on a client that keeps room others wait for
        without using it."""

        pool = self._memory.held
        if pool is None or not self._reserved:
            return await self._receive()
        started = anyio.current_time()
        message: Message | None = None
        failure: Exception | None = None

        async def watch() -> None:
            # The receive is cancelled only to refuse the body: one cancelled
            # and tried again could lose a piece of it.
            while True:
                await anyio.sleep(_CONTESTED_CHECK_SECONDS)
                if pool.contested and self._pause_left < anyio.current_time() - started:
                    group.cancel_scope.cancel()

        async with anyio.create_task_group() as group:
            group.start_soon(watch)
            try:
                message = await self._receive()
            except Exception as error:
                # Raised outside the group, which would wrap it.
                failure = error
            group.cancel_scope.cancel()
        if failure is not None:
            raise failure
        self._pause_left -= anyio.current_time() - started
        if message is None or (self._pause_left < 0 and pool.contested):
            self._body_complete = True
            raise _too_slow()
        self._pause_left = min(
            self._pause_left
            + len(message.get("body", b"")) / _CONTESTED_BYTES_PER_SECOND,
            _CONTESTED_PAUSE_SECONDS,
        )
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
            return await self._receive_unless_in_the_way()
        # A spent bound still gets one receive that does not wait: what the
        # server already buffered while the handler was busy is read.  Only
        # one, or a client dripping at the handler's pace would always have
        # its next chunk ready.
        timeout = min(bounds)
        message: Message | None = None
        if timeout > 0 or not self._spent_receive_tried:
            self._spent_receive_tried = timeout <= 0
            with anyio.move_on_after(max(timeout, 0)):
                message = await self._receive_unless_in_the_way()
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
            raise _too_slow()
        return message


class RequestBodyLimitMiddleware:
    """Pure ASGI middleware enforcing :class:`RequestBodyLimits`."""

    def __init__(self, app: ASGIApp, *, limits: RequestBodyLimits) -> None:
        self.app = app
        self.limits = limits
        self._memory = _BodyMemory(limits)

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
            memory=self._memory,
        )
        response_started = False
        # A refusal of a body that holds a share is sent only after the
        # application let go of the body: until then the exception being
        # answered keeps all of it, and a client that does not read its answer
        # would keep the share for as long as it likes.
        deferred: list[Message] | None = None

        async def tracking_send(message: Message) -> None:
            nonlocal response_started, deferred
            if message["type"] == "http.response.start":
                response_started = True
                if limited_receive.holds_parsed and message["status"] >= 400:
                    deferred = []
            if deferred is not None:
                deferred.append(message)
                return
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
                scope,
                receive,
                send,
                rejection.status_code,
                rejection.detail,
                headers=rejection.headers,
            )
        finally:
            limited_receive.release_parsed()
            try:
                for message in deferred or ():
                    await send(message)
            finally:
                limited_receive.release()

    @staticmethod
    async def _reject(
        scope: Scope,
        receive: Receive,
        send: Send,
        status_code: int,
        detail: Any,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        response = JSONResponse(
            {"detail": detail},
            status_code=status_code,
            headers=_CLOSE_HEADERS if headers is None else headers,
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


def stream_request_body(
    request: Request, *, held_bytes: int = DEFAULT_STREAMED_BODY_HELD_BYTES
) -> AsyncIterator[bytes]:
    """Read a body in pieces, for a route that does not keep it in memory.

    The bodies in flight share :attr:`RequestBodyLimits.max_held_bytes`, and a
    body counts there with its whole size, because the kit cannot see what
    becomes of it. A 1 GiB upload written to disk as it arrives would keep
    every other large body waiting that way. Read through this function it
    counts with ``held_bytes`` at most, and takes no share of
    ``max_parsed_bytes``::

        @router.post("/imports")
        @request_body_limit(1024 * MiB)
        async def upload(request: Request, user: User = Depends(get_user)):
            async for piece in stream_request_body(request):
                ...  # write it to disk

    ``held_bytes`` is what the route really keeps at its peak, copies
    included; the default suits one that collects 1 MiB before each write. A
    route that keeps the body, or parses it in memory, uses
    ``request.body()`` or a body parameter instead.

    The route says so by reading, not with a marker, so it holds only after
    its dependencies let the request in, and only for a body nobody has read
    before. The route's cap, the timeouts and the wait for room stay.
    """

    _validate_max_bytes(held_bytes, name="held_bytes")
    reading = request.scope.get(_BODY_READING_KEY)
    if reading is not None and not reading.started:
        reading.held_bytes = held_bytes
    return request.stream()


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
