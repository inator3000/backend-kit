"""PostgreSQL proof that one failing search provider leaves the next usable.

On PostgreSQL a failed statement aborts the whole transaction ("current
transaction is aborted, commands ignored until end of transaction block"),
which SQLite does not do: without a savepoint per provider every group after
a failing one would fail too. Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL
is set; the ``postgres-release-gate`` job sets it.
"""

from __future__ import annotations

import os
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.context import OperationContext
from inator_backend_kit.search import SearchRegistry, SearchRequest, run_search
from test_search import WS_A, Broken, Notes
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
