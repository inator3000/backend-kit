"""On SQLite a savepoint belongs to its session's transaction, as on PostgreSQL.

pysqlite only begins a transaction before an INSERT, UPDATE or DELETE. A
session that had only read when it opened ``begin_nested()`` sent SAVEPOINT
with no transaction around it; SQLite then starts one for the savepoint
alone, and releasing it commits. The savepoint's writes were visible to every
other connection at once and stayed after the session rolled back: between
the release and the commit, another request could delete what had just been
added (thinginator3000's add-to-list race answered 500).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from inator_backend_kit import EngineConfig, create_async_session_bundle
from inator_backend_kit.testing import sqlite_test_engine, sqlite_test_sync_engine

pytestmark = pytest.mark.asyncio


class _TestEngine:
    """``sqlite_test_engine`` shaped like a session bundle."""

    def __init__(self, path: Path) -> None:
        self.engine = sqlite_test_engine(path)
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def dispose(self) -> None:
        await self.engine.dispose()


@pytest_asyncio.fixture(params=["foreign-keys", "no-foreign-keys", "test-engine"])
async def bundle(request, tmp_path: Path) -> AsyncIterator:
    path = tmp_path / "kit.db"
    if request.param == "test-engine":
        bundle = _TestEngine(path)
    else:
        bundle = create_async_session_bundle(
            f"sqlite+aiosqlite:///{path}",
            config=EngineConfig(sqlite_foreign_keys=request.param == "foreign-keys"),
        )
    async with bundle.engine.begin() as connection:
        await connection.execute(text("CREATE TABLE note (id INTEGER PRIMARY KEY)"))
    try:
        yield bundle
    finally:
        await bundle.dispose()


async def _rows(bundle) -> int:
    """What another connection sees: only committed rows."""

    async with bundle.engine.connect() as other:
        return (await other.execute(text("SELECT count(*) FROM note"))).scalar_one()


async def test_a_released_savepoint_is_not_committed_before_its_session(bundle) -> None:
    async with bundle.session_factory() as session:
        await session.execute(text("SELECT count(*) FROM note"))
        async with session.begin_nested():
            await session.execute(text("INSERT INTO note (id) VALUES (1)"))

        assert await _rows(bundle) == 0
        await session.commit()

    assert await _rows(bundle) == 1


async def test_rolling_back_the_session_undoes_a_released_savepoint(bundle) -> None:
    async with bundle.session_factory() as session:
        await session.execute(text("SELECT count(*) FROM note"))
        async with session.begin_nested():
            await session.execute(text("INSERT INTO note (id) VALUES (1)"))
        await session.rollback()

    assert await _rows(bundle) == 0


async def test_a_savepoint_after_a_write_still_rolls_back_alone(bundle) -> None:
    async with bundle.session_factory() as session:
        await session.execute(text("INSERT INTO note (id) VALUES (1)"))
        nested = await session.begin_nested()
        await session.execute(text("INSERT INTO note (id) VALUES (2)"))
        await nested.rollback()
        await session.commit()

    async with bundle.engine.connect() as other:
        ids = (await other.execute(text("SELECT id FROM note"))).scalars().all()
    assert ids == [1]


async def test_a_savepoint_that_only_read_leaves_no_lock_once_released(bundle) -> None:
    """A search in a savepoint, then another session writes: no waiting.

    The other connection's busy timeout is 0, so a SHARED lock still held
    by the first session fails its commit at once instead of after 5 s.
    """

    async with bundle.session_factory() as session:
        await session.execute(text("SELECT count(*) FROM note"))
        async with session.begin_nested():
            await session.execute(text("SELECT count(*) FROM note"))

        async with bundle.engine.connect() as other:
            await other.exec_driver_sql("PRAGMA busy_timeout = 0")
            await other.execute(text("INSERT INTO note (id) VALUES (1)"))
            await other.commit()

        assert (await session.execute(text("SELECT count(*) FROM note"))).scalar_one() == 1
        await session.commit()


async def test_a_savepoint_on_an_autocommit_connection_commits_on_release(bundle) -> None:
    async with bundle.engine.connect() as connection:
        autocommit = await connection.execution_options(isolation_level="AUTOCOMMIT")
        async with autocommit.begin_nested():
            await autocommit.execute(text("INSERT INTO note (id) VALUES (1)"))
        assert await _rows(bundle) == 1

    assert await _rows(bundle) == 1


async def test_the_sync_test_engine_keeps_a_savepoint_in_its_transaction(tmp_path: Path) -> None:
    engine = sqlite_test_sync_engine(tmp_path / "kit.db")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE note (id INTEGER PRIMARY KEY)"))
        with Session(engine) as session:
            session.execute(text("SELECT count(*) FROM note"))
            with session.begin_nested():
                session.execute(text("INSERT INTO note (id) VALUES (1)"))
            session.rollback()
        with engine.connect() as other:
            assert other.execute(text("SELECT count(*) FROM note")).scalar_one() == 0
    finally:
        engine.dispose()
