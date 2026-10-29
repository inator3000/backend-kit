"""CommitCheck on PostgreSQL: a failed commit is judged by its transaction's
status, so a COMMIT still being applied never loses its files.

INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL; the test
creates and drops its own table there.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from enum import StrEnum
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from inator_backend_kit import DiskSpaceGuard
from inator_backend_kit.file_storage import (
    CommitCheck,
    DiskFileStore,
    write_all_then_commit,
    write_then_commit,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.skipif(not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set"),
    pytest.mark.asyncio,
]


class Variant(StrEnum):
    ORIGINAL = "orig"


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[tuple[AsyncEngine, str]]:
    engine = create_async_engine(POSTGRES_URL)
    table = f"kit_commit_check_{uuid4().hex[:12]}"
    async with engine.begin() as connection:
        await connection.execute(text(f"CREATE TABLE {table} (id uuid PRIMARY KEY)"))
    try:
        yield engine, table
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP TABLE {table}"))
        await engine.dispose()


def _check(engine: AsyncEngine, table: str, file_id) -> CommitCheck:
    async def row_exists(session: AsyncSession) -> bool:
        found = await session.scalar(
            text(f"SELECT count(*) FROM {table} WHERE id = :id"), {"id": file_id}
        )
        return found == 1

    return CommitCheck(lambda: AsyncSession(engine), row_exists)


async def test_the_transaction_status_answers_committed_aborted_and_in_progress(engine) -> None:
    engine, table = engine

    committed_id = uuid4()
    check = _check(engine, table, committed_id)
    async with AsyncSession(engine) as session:
        await session.execute(text(f"INSERT INTO {table} VALUES (:id)"), {"id": committed_id})
        await check.capture(session)
        assert check.transaction_id is not None
        # The transaction is open: neither committed nor aborted yet.
        assert await check() is None
        await session.commit()
    assert await check() is True

    aborted_id = uuid4()
    check = _check(engine, table, aborted_id)
    async with AsyncSession(engine) as session:
        await session.execute(text(f"INSERT INTO {table} VALUES (:id)"), {"id": aborted_id})
        await check.capture(session)
        await session.rollback()
    assert await check() is False


async def test_without_a_captured_id_the_row_decides(engine) -> None:
    engine, table = engine
    file_id = uuid4()
    check = _check(engine, table, file_id)
    assert await check() is False
    async with AsyncSession(engine) as session:
        await session.execute(text(f"INSERT INTO {table} VALUES (:id)"), {"id": file_id})
        await session.commit()
    assert await check() is True


async def test_write_then_commit_judges_a_failed_commit_by_its_transaction(
    engine, tmp_path
) -> None:
    engine, table = engine
    stats = SimpleNamespace(f_bavail=10**12, f_frsize=1)
    store = DiskFileStore(
        tmp_path / "files",
        DiskSpaceGuard(tmp_path, 0, statvfs=lambda _path: stats),
        variants=Variant,
    )
    workspace_id = uuid4()

    async def upload(*, lose_answer: bool) -> object:
        file_id = uuid4()
        check = _check(engine, table, file_id)

        async def commit() -> None:
            async with AsyncSession(engine) as session:
                await session.execute(text(f"INSERT INTO {table} VALUES (:id)"), {"id": file_id})
                await check.capture(session)
                if lose_answer:
                    await session.commit()
                    raise ConnectionResetError("the answer to COMMIT was lost")
                raise LookupError("refused before COMMIT")

        with pytest.raises((ConnectionResetError, LookupError)):
            await write_then_commit(
                store, workspace_id, file_id, {Variant.ORIGINAL: b"raw"}, commit, committed=check
            )
        return file_id

    applied = await upload(lose_answer=True)
    refused = await upload(lose_answer=False)
    assert store.path(workspace_id, applied, Variant.ORIGINAL).exists()
    assert not store.path(workspace_id, refused, Variant.ORIGINAL).exists()


async def test_a_batch_is_judged_by_its_one_transaction(engine, tmp_path) -> None:
    engine, table = engine
    stats = SimpleNamespace(f_bavail=10**12, f_frsize=1)
    store = DiskFileStore(
        tmp_path / "files",
        DiskSpaceGuard(tmp_path, 0, statvfs=lambda _path: stats),
        variants=Variant,
    )
    workspace_id = uuid4()

    async def upload(*, lose_answer: bool) -> list:
        file_ids = [uuid4(), uuid4()]
        check = _check(engine, table, file_ids[0])

        async def commit() -> None:
            async with AsyncSession(engine) as session:
                for file_id in file_ids:
                    await session.execute(
                        text(f"INSERT INTO {table} VALUES (:id)"), {"id": file_id}
                    )
                await check.capture(session)
                if lose_answer:
                    await session.commit()
                    raise ConnectionResetError("the answer to COMMIT was lost")
                raise LookupError("refused before COMMIT")

        with pytest.raises((ConnectionResetError, LookupError)):
            await write_all_then_commit(
                store,
                workspace_id,
                {file_id: {Variant.ORIGINAL: b"raw"} for file_id in file_ids},
                commit,
                committed=check,
            )
        return file_ids

    applied = await upload(lose_answer=True)
    refused = await upload(lose_answer=False)
    assert all(store.path(workspace_id, i, Variant.ORIGINAL).exists() for i in applied)
    assert not any(store.path(workspace_id, i, Variant.ORIGINAL).exists() for i in refused)
