"""``event_stream``: an open event stream keeps checking that its client may
still read it, and keeps quiet streams alive.

Before, a route's dependencies authorized a stream once, when it opened;
steam's account events kept streaming to a tab after sign-out or a removed
role. Each case drives the response body a client would read.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from inator_backend_kit import ServerSentEvent, event_stream


async def _forever():
    count = 0
    while True:
        count += 1
        yield ServerSentEvent({"n": count}, event="tick")
        await asyncio.sleep(0.01)


async def _quiet(closed: list[str]):
    try:
        await asyncio.Event().wait()
        yield "never"
    finally:
        closed.append("frames closed")


async def _read(response, limit: int = 1000) -> list[str]:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)
        if len(chunks) >= limit:
            break
    return chunks


@pytest.mark.asyncio
async def test_a_revoked_client_gets_one_revoked_event_and_the_stream_ends() -> None:
    allowed = True
    checks = 0

    async def still_allowed() -> bool:
        nonlocal checks
        checks += 1
        return allowed

    response = event_stream(_forever(), recheck=still_allowed, recheck_seconds=0.05)
    chunks: list[str] = []

    async def read() -> None:
        async for chunk in response.body_iterator:
            chunks.append(chunk)

    reader = asyncio.create_task(read())
    await asyncio.sleep(0.12)
    assert checks >= 1 and not reader.done()
    allowed = False
    await asyncio.wait_for(reader, timeout=2)

    assert chunks[0].startswith("event: tick\ndata: {\"n\":1}")
    assert chunks[-1] == 'event: revoked\ndata: {"reason":"access_revoked"}\n\n'
    assert sum("revoked" in chunk for chunk in chunks) == 1
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-accel-buffering"] == "no"
    assert response.headers["cache-control"] == "no-cache"


@pytest.mark.asyncio
async def test_a_recheck_that_fails_closes_the_stream(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken() -> bool:
        raise RuntimeError("database down")

    response = event_stream(_forever(), recheck=broken, recheck_seconds=0.05)

    with caplog.at_level(logging.WARNING):
        chunks = await asyncio.wait_for(_read(response), timeout=2)

    assert "event: revoked" in chunks[-1]
    assert "recheck failed" in caplog.text


@pytest.mark.asyncio
async def test_a_quiet_stream_sends_keepalives_and_max_age_ends_it() -> None:
    closed: list[str] = []
    response = event_stream(
        _quiet(closed),
        recheck=None,
        keepalive_seconds=0.03,
        max_age_seconds=0.2,
    )

    chunks = await asyncio.wait_for(_read(response), timeout=2)

    assert 3 <= len(chunks) and set(chunks) == {": keep-alive\n\n"}
    assert closed == ["frames closed"]


@pytest.mark.asyncio
async def test_the_stream_ends_with_its_frames() -> None:
    async def two():
        yield "first\nline"
        yield ServerSentEvent("x", id="7", retry_ms=1000)

    response = event_stream(two(), recheck=None)

    assert await _read(response) == [
        "data: first\ndata: line\n\n",
        "id: 7\nretry: 1000\ndata: x\n\n",
    ]
    # Only CR, LF and CRLF break SSE lines; other separators are data.
    assert ServerSentEvent("a\u2028b\r\nc\n").encode() == (
        "data: a\u2028b\ndata: c\ndata: \n\n"
    )


def test_timings_must_be_positive() -> None:
    with pytest.raises(ValueError, match="recheck_seconds"):
        event_stream(_forever(), recheck=None, recheck_seconds=0)
    with pytest.raises(ValueError, match="send_timeout_seconds"):
        event_stream(_forever(), recheck=None, send_timeout_seconds=0)
    with pytest.raises(ValueError, match="event must be one line"):
        ServerSentEvent("x", event="a\nb").encode()


class _Client:
    """The ASGI side of a client: ``take`` returns once it has read one message."""

    def __init__(self, take) -> None:
        self.take = take
        self.body: list[bytes] = []
        self.finished = False

    async def send(self, message) -> None:
        if message["type"] != "http.response.body":
            return
        await self.take(message)
        self.body.append(message["body"])
        self.finished = not message.get("more_body", False)

    async def receive(self):
        await asyncio.Event().wait()

    async def open(self, response) -> None:
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        await response(scope, self.receive, self.send)


@pytest.mark.asyncio
async def test_a_client_that_stops_reading_gives_its_stream_back() -> None:
    closed: list[str] = []
    checks = 0

    async def frames():
        try:
            while True:
                yield "x"
        finally:
            closed.append("frames closed")

    async def signed_out() -> bool:
        nonlocal checks
        checks += 1
        return False

    async def never(_message) -> None:
        await asyncio.Event().wait()

    client = _Client(never)
    response = event_stream(
        frames(), recheck=signed_out, recheck_seconds=0.01, send_timeout_seconds=0.05
    )
    await asyncio.wait_for(client.open(response), timeout=5)
    # What the frames held (a stream slot) is free once the response returns.
    assert closed == ["frames closed"]
    assert not client.finished
    assert checks == 0


@pytest.mark.asyncio
async def test_a_slow_client_that_reads_gets_the_whole_of_a_long_event() -> None:
    long = "x" * 200_000

    async def frames():
        yield long

    async def slowly(message) -> None:
        # So slow that the event takes several times the limit.
        await asyncio.sleep(len(message["body"]) / 1_000_000)

    client = _Client(slowly)
    response = event_stream(frames(), recheck=None, send_timeout_seconds=0.08)
    await asyncio.wait_for(client.open(response), timeout=10)
    assert client.finished
    assert b"".join(client.body).decode() == f"data: {long}\n\n"
