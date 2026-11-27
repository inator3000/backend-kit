"""A search nobody waits for any more stops spending the database.

The search dialog asks again on every keystroke and aborts the previous
request. Without these rules each aborted request still ran every provider
to its end, and a fast typist's requests queued on the connection pool:
typing a login took seconds longer than pasting it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlencode
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from inator_backend_kit.context import OperationContext
from inator_backend_kit.search import (
    SEARCH_CANCELLED,
    SearchCancelled,
    SearchHit,
    SearchRegistry,
    SearchRequest,
    SearchResult,
    run_search,
)
from test_search import WS_A, Notes, _app, _database


async def _get(
    app, query: dict[str, str], *, actor: str = "1", gone: Callable[[], bool] = lambda: False
) -> tuple[int, dict]:
    """One ``GET /api/search`` straight through ASGI; ``gone`` tells when the
    client has hung up (what a browser's aborted fetch looks like)."""

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/search",
        "raw_path": b"/api/search",
        "root_path": "",
        "query_string": urlencode(query).encode(),
        "headers": [(b"host", b"test"), (b"x-actor", actor.encode())],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }

    async def receive() -> dict:
        if gone():
            return {"type": "http.disconnect"}
        return {"type": "http.request", "body": b"", "more_body": False}

    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(body)


@dataclass
class Recorder:
    """Records being asked; ``then`` runs inside the provider's savepoint."""

    key: str
    asked: list[str]
    then: Callable[..., object] | None = None
    label: str = "Recorder"
    roles: frozenset[str] | None = None

    async def search(self, request, *, context, db) -> SearchResult:
        self.asked.append(f"{self.key}:{request.text}")
        if self.then is not None:
            result = self.then(request, db)
            if asyncio.iscoroutine(result):
                await result
        return SearchResult(hits=[SearchHit(id="1", title=request.text, url="/x")])


@dataclass
class Gate:
    """Holds a search for ``slow`` inside its savepoint (after writing a row
    there) until ``release`` is set; answers any other text at once."""

    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: list[str] = field(default_factory=list)
    key: str = "gate"
    label: str = "Gate"
    roles: frozenset[str] | None = None

    async def search(self, request, *, context, db) -> SearchResult:
        if request.text == "slow":
            await db.execute(text("insert into notes values ('gate', 'x', 'Gate row')"))
            self.entered.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.append(f"{context.actor_id}:{request.text}")
                raise
        return SearchResult(hits=[SearchHit(id="1", title=request.text, url="/x")])


@pytest.mark.asyncio
async def test_a_client_that_hung_up_is_asked_no_further_provider(tmp_path) -> None:
    asked: list[str] = []
    gone = [False]
    app, engine = _app(
        tmp_path,
        [
            Recorder("first", asked, then=lambda request, db: gone.__setitem__(0, True)),
            Recorder("second", asked),
        ],
    )
    try:
        status, body = await _get(app, {"q": "rack"}, gone=lambda: gone[0])
        assert asked == ["first:rack"]
        assert status == 409 and body["detail"]["code"] == SEARCH_CANCELLED
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_new_search_by_the_same_actor_cancels_the_running_one(tmp_path) -> None:
    gate = Gate()
    app, engine = _app(tmp_path, [gate])
    try:
        first = asyncio.create_task(_get(app, {"q": "slow"}, actor="1"))
        await asyncio.wait_for(gate.entered.wait(), 5)
        second_status, second = await asyncio.wait_for(
            _get(app, {"q": "fast"}, actor="1"), 5
        )
        first_status, first_body = await asyncio.wait_for(first, 5)

        assert gate.cancelled == ["1:slow"]
        assert first_status == 409 and first_body["detail"]["code"] == SEARCH_CANCELLED
        assert second_status == 200
        assert [hit["title"] for hit in second["groups"][0]["hits"]] == ["fast"]
        # The cancelled request gave its connection back and its row is gone.
        assert engine.pool.checkedout() == 0
        async with engine.connect() as connection:
            rows = await connection.execute(text("select count(*) from notes where id = 'gate'"))
            assert rows.scalar_one() == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_different_actors_do_not_cancel_each_other(tmp_path) -> None:
    gate = Gate()
    app, engine = _app(tmp_path, [gate])
    try:
        first = asyncio.create_task(_get(app, {"q": "slow"}, actor="1"))
        await asyncio.wait_for(gate.entered.wait(), 5)
        second_status, _ = await asyncio.wait_for(_get(app, {"q": "fast"}, actor="2"), 5)
        gate.release.set()
        first_status, first_body = await asyncio.wait_for(first, 5)

        assert gate.cancelled == []
        assert second_status == 200
        assert first_status == 200
        assert [hit["title"] for hit in first_body["groups"][0]["hits"]] == ["slow"]
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_finished_search_leaves_the_actor_free_to_search_again(tmp_path) -> None:
    asked: list[str] = []
    app, engine = _app(tmp_path, [Recorder("only", asked)])
    try:
        for text_ in ("a", "b"):
            status, _ = await _get(app, {"q": text_}, actor="1")
            assert status == 200
        assert asked == ["only:a", "only:b"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_run_search_stops_before_the_next_provider_once_told_to(tmp_path) -> None:
    asked: list[str] = []
    stop = [False]

    async def stopped() -> bool:
        return stop[0]

    engine = create_async_engine(_database(tmp_path))
    try:
        async with async_sessionmaker(engine, class_=AsyncSession)() as db, db.begin():
            with pytest.raises(SearchCancelled):
                await run_search(
                    SearchRegistry(
                        [
                            Recorder("one", asked, then=lambda r, d: stop.__setitem__(0, True)),
                            Recorder("two", asked),
                        ]
                    ),
                    SearchRequest(text="rack"),
                    context=OperationContext(actor_id=1, workspace_id=WS_A),
                    db=db,
                    stopped=stopped,
                )
        assert asked == ["one:rack"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_cancelled_provider_leaves_the_session_usable_and_its_writes_undone(
    tmp_path,
) -> None:
    gate = Gate()
    engine = create_async_engine(_database(tmp_path))
    try:
        async with async_sessionmaker(engine, class_=AsyncSession)() as db, db.begin():
            work = asyncio.create_task(
                run_search(
                    SearchRegistry([gate]),
                    SearchRequest(text="slow"),
                    context=OperationContext(actor_id=1, workspace_id=UUID(int=1)),
                    db=db,
                )
            )
            await asyncio.wait_for(gate.entered.wait(), 5)
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work

            assert not db.in_nested_transaction()
            out = await run_search(
                SearchRegistry([Notes()]),
                SearchRequest(text="rack"),
                context=OperationContext(actor_id=1, workspace_id=WS_A),
                db=db,
            )
            assert [hit.title for hit in out.groups[0].hits] == ["Rack 2"]
            rows = await db.execute(text("select count(*) from notes where id = 'gate'"))
            assert rows.scalar_one() == 0
        assert engine.pool.checkedout() == 0
    finally:
        await engine.dispose()
