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
    with pytest.raises(ValueError, match="event must be one line"):
        ServerSentEvent("x", event="a\nb").encode()
