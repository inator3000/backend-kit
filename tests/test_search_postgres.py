"""PostgreSQL proof that one failing search provider leaves the next usable.

On PostgreSQL a failed statement aborts the whole transaction ("current
transaction is aborted, commands ignored until end of transaction block"),
which SQLite does not do: without a savepoint per provider every group after
a failing one would fail too. Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL
is set; the ``postgres-release-gate`` job sets it.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from time import monotonic
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.context import OperationContext
from inator_backend_kit.search import (
    SEARCH_CANCELLED,
    SearchConfig,
    SearchHit,
    SearchRegistry,
    SearchRequest,
    SearchResult,
    create_search_router,
    run_search,
)
from test_search import WS_A, Broken, Notes
from test_search_cancel import _get
from test_storable_text_postgres import scratch_database

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@pytest.mark.asyncio
async def test_a_failing_provider_does_not_abort_the_next_on_postgresql() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "create table notes (id text primary key, workspace_id text, title text)"
                    )
                )
                await connection.execute(
                    text("insert into notes values ('a0', :ws, 'Rack 2')"),
                    {"ws": str(WS_A)},
                )
            async with async_sessionmaker(engine)() as db, db.begin():
                out = await run_search(
                    SearchRegistry([Broken(), Notes()]),
                    SearchRequest(text="rack"),
                    context=OperationContext(actor_id=1, workspace_id=UUID(str(WS_A))),
                    db=db,
                )
        finally:
            await engine.dispose()

    broken, notes = out.groups
    assert broken.error == "unavailable"
    assert notes.error is None
    assert [hit.title for hit in notes.hits] == ["Rack 2"]



@pytest.mark.asyncio
async def test_a_superseded_search_stops_its_statement_and_frees_its_connection_on_postgresql() -> (
    None
):
    """A newer keystroke cancels a search mid-statement: the statement must
    stop on the server and the connection leave the request, or every
    abandoned search keeps a pool slot and a backend busy. (SQLAlchemy
    discards a connection whose statement was cancelled, so the request's
    transaction ends with it; the cancelled request answers 409 anyway.)"""

    entered = asyncio.Event()

    @dataclass
    class Sleeper:
        key: str = "sleeper"
        label: str = "Sleeper"
        roles: frozenset[str] | None = None

        async def search(self, request, *, context, db) -> SearchResult:
            if request.text == "slow":
                await db.execute(text("insert into notes values ('gate', 'x', 'Gate')"))
                entered.set()
                await db.execute(text("select pg_sleep(30)"))
            return SearchResult(hits=[SearchHit(id="1", title=request.text, url="/x")])

    async with scratch_database() as url:
        engine = create_async_engine(url, pool_size=2, max_overflow=0)
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "create table notes (id text primary key, workspace_id text, title text)"
                    )
                )
            sessions = async_sessionmaker(engine, expire_on_commit=False)

            async def db():
                async with sessions() as session, session.begin():
                    yield session

            def context() -> OperationContext:
                return OperationContext(actor_id=1, workspace_id=UUID(str(WS_A)))

            app = FastAPI()
            app.include_router(
                create_search_router(
                    SearchConfig(SearchRegistry([Sleeper()]), context=context, db=db)
                ),
                prefix="/api",
            )
            first = asyncio.create_task(_get(app, {"q": "slow", "client": "box1"}))
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.sleep(0.2)
            started = monotonic()
            second_status, second = await asyncio.wait_for(_get(app, {"q": "fast", "client": "box1"}), 5)
            first_status, first_body = await asyncio.wait_for(first, 5)

            assert monotonic() - started < 5
            assert first_status == 409
            assert first_body["detail"]["code"] == SEARCH_CANCELLED
            assert second_status == 200
            assert [hit["title"] for hit in second["groups"][0]["hits"]] == ["fast"]
            assert engine.pool.checkedout() == 0
            async with engine.connect() as connection:
                gate = await connection.execute(
                    text("select count(*) from notes where id = 'gate'")
                )
                assert gate.scalar_one() == 0
                sleeping = await connection.execute(
                    text(
                        "select count(*) from pg_stat_activity"
                        " where query like 'select pg_sleep%' and state = 'active'"
                    )
                )
                assert sleeping.scalar_one() == 0
        finally:
            await engine.dispose()
