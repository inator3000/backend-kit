"""Server-sent-events responses that recheck access while they stay open.

A route's dependencies authorize the request once, when the stream opens. An
event stream can stay open for hours, so a sign-out, a revoked session or a
removed role did not reach a tab that was already listening. :func:`event_stream`
calls the application's ``recheck`` every ``recheck_seconds``; when it answers
``False`` (or raises), the client gets one ``revoked`` event and the stream
ends. In between, a comment line every ``keepalive_seconds`` keeps proxies
from closing a quiet stream, and ``max_age_seconds`` can end a stream so the
browser's ``EventSource`` reconnects through the route's dependencies again.

A client that stops reading stops the stream too: the server waits for it with
an event half sent, and no recheck runs meanwhile. ``send_timeout_seconds``
bounds that wait, after which the stream is dropped and ``frames`` is closed.

The stream ends when ``frames`` ends; a disconnected client or a server
shutdown cancels it (run the server with :func:`serve_app` so shutdown does
not wait for it).
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from starlette.responses import StreamingResponse
from starlette.types import Message, Send

_logger = logging.getLogger(__name__)

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
"""Headers every event stream carries: no caching, no proxy buffering."""

REVOKED_EVENT = "revoked"
"""The event an ended authorization sends before the stream closes."""

KEEPALIVE_FRAME = ": keep-alive\n\n"

# The time limit is for one piece, not for a whole event: a slow client that
# keeps reading gets a long event through, however long that takes in all.
_SEND_PIECE_BYTES = 16 * 1024


@dataclass(frozen=True, slots=True)
class ServerSentEvent:
    """One event. ``data`` that is not a string is sent as compact JSON."""

    data: Any
    event: str | None = None
    id: str | None = None
    retry_ms: int | None = None

    def encode(self) -> str:
        data = (
            self.data
            if isinstance(self.data, str)
            else json.dumps(self.data, separators=(",", ":"))
        )
        lines: list[str] = []
        for name, value in (("event", self.event), ("id", self.id)):
            if value is not None:
                if "\n" in value or "\r" in value:
                    raise ValueError(f"SSE {name} must be one line")
                lines.append(f"{name}: {value}")
        if self.retry_ms is not None:
            lines.append(f"retry: {int(self.retry_ms)}")
        # The SSE line breaks only (CR, LF, CRLF); a trailing one stays.
        lines.extend(f"data: {line}" for line in re.split(r"\r\n|\r|\n", data))
        return "\n".join(lines) + "\n\n"


type AccessRecheck = Callable[[], Awaitable[bool]]
"""Answers whether the stream's client may still receive it."""


def _positive(name: str, value: float | None) -> None:
    if value is not None and (isinstance(value, bool) or not value > 0):
        raise ValueError(f"{name} must be a positive number of seconds or None")


class _ClientStoppedReading(Exception):
    pass


class _EventStreamResponse(StreamingResponse):
    """A streaming response that gives up on a client that takes nothing."""

    send_timeout_seconds: float | None = None

    async def stream_response(self, send: Send) -> None:
        async def deliver(message: Message) -> None:
            limit = asyncio.timeout(self.send_timeout_seconds)
            try:
                async with limit:
                    await send(message)
            except TimeoutError:
                # The server's own TimeoutError is a lost connection, not ours.
                if limit.expired():
                    raise _ClientStoppedReading from None
                raise

        async def send_in_pieces(message: Message) -> None:
            body = message.get("body", b"")
            while len(body) > _SEND_PIECE_BYTES:
                await deliver(
                    {**message, "body": body[:_SEND_PIECE_BYTES], "more_body": True}
                )
                body = body[_SEND_PIECE_BYTES:]
            await deliver({**message, "body": body} if "body" in message else message)

        try:
            await super().stream_response(send_in_pieces)
        except _ClientStoppedReading:
            # Returning with the body unfinished makes the server close the
            # connection; another message would wait behind the same client.
            _logger.info(
                "An event stream's client took nothing for %g seconds; closing it",
                self.send_timeout_seconds,
            )
            close = getattr(self.body_iterator, "aclose", None)
            if close is not None:
                await close()


def event_stream(
    frames: AsyncIterable[ServerSentEvent | str],
    *,
    recheck: AccessRecheck | None,
    recheck_seconds: float = 60.0,
    keepalive_seconds: float | None = 15.0,
    max_age_seconds: float | None = None,
    send_timeout_seconds: float | None = 60.0,
    revoked_data: Any = None,
    headers: dict[str, str] | None = None,
) -> StreamingResponse:
    """A ``text/event-stream`` response over ``frames``.

    A ``str`` frame is the data of an unnamed event. ``frames`` is advanced
    from a separate task per item: do not hold a cancel scope or task group
    open across a ``yield``. ``recheck`` is required
    on purpose: pass ``None`` only for a stream with nothing to protect. It
    runs outside the request's dependencies, so it opens its own database
    session. ``send_timeout_seconds`` is how long the client may take nothing
    of what is being sent before the stream is dropped (``None``: forever); a
    slow client that keeps reading stays. ``revoked_data`` is the ``revoked`` event's data (default
    ``{"reason": "access_revoked"}``).
    """

    _positive("recheck_seconds", recheck_seconds)
    _positive("keepalive_seconds", keepalive_seconds)
    _positive("max_age_seconds", max_age_seconds)
    _positive("send_timeout_seconds", send_timeout_seconds)
    revoked = ServerSentEvent(
        {"reason": "access_revoked"} if revoked_data is None else revoked_data,
        event=REVOKED_EVENT,
    ).encode()
    response = _EventStreamResponse(
        _stream(
            frames,
            recheck=recheck,
            recheck_seconds=recheck_seconds,
            keepalive_seconds=keepalive_seconds,
            max_age_seconds=max_age_seconds,
            revoked=revoked,
        ),
        media_type="text/event-stream",
        headers={**SSE_HEADERS, **(headers or {})},
    )
    response.send_timeout_seconds = send_timeout_seconds
    return response


async def _still_allowed(recheck: AccessRecheck) -> bool:
    try:
        return bool(await recheck())
    except Exception:
        # Fail closed: a check that cannot run does not keep a stream open.
        _logger.warning("Event stream access recheck failed; closing it", exc_info=True)
        return False


async def _stream(
    frames: AsyncIterable[ServerSentEvent | str],
    *,
    recheck: AccessRecheck | None,
    recheck_seconds: float,
    keepalive_seconds: float | None,
    max_age_seconds: float | None,
    revoked: str,
) -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    next_check = started + recheck_seconds
    last_sent = started
    iterator = aiter(frames)
    pending: asyncio.Future[ServerSentEvent | str] | None = None
    try:
        while True:
            now = loop.time()
            if max_age_seconds is not None and now - started >= max_age_seconds:
                return
            if recheck is not None and now >= next_check:
                if not await _still_allowed(recheck):
                    yield revoked
                    return
                next_check = loop.time() + recheck_seconds
            if pending is None:
                pending = asyncio.ensure_future(anext(iterator))
            deadlines = [next_check] if recheck is not None else []
            if keepalive_seconds is not None:
                deadlines.append(last_sent + keepalive_seconds)
            if max_age_seconds is not None:
                deadlines.append(started + max_age_seconds)
            timeout = max(0.0, min(deadlines) - loop.time()) if deadlines else None
            done, _ = await asyncio.wait({pending}, timeout=timeout)
            if pending in done:
                finished, pending = pending, None
                try:
                    frame = finished.result()
                except StopAsyncIteration:
                    return
                yield frame.encode() if isinstance(frame, ServerSentEvent) else (
                    ServerSentEvent(frame).encode()
                )
                last_sent = loop.time()
            elif (
                keepalive_seconds is not None
                and loop.time() >= last_sent + keepalive_seconds
            ):
                yield KEEPALIVE_FRAME
                last_sent = loop.time()
    finally:
        if pending is not None:
            pending.cancel()
            # Let the frames generator unwind before it is closed; wait()
            # does not raise the pending task's cancellation.
            await asyncio.wait({pending})
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()


__all__ = [
    "AccessRecheck",
    "KEEPALIVE_FRAME",
    "REVOKED_EVENT",
    "SSE_HEADERS",
    "ServerSentEvent",
    "event_stream",
]
