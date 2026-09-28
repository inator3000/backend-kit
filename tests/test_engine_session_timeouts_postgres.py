"""PostgreSQL proof that ``EngineConfig`` session timeouts reach the server.

The timeouts are PostgreSQL session settings, so only a real server can show
that a query is cancelled, an idle transaction is ended, and a server default
is left alone when they are unset. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose role
may CREATE DATABASE; asyncpg is in the locked ``test`` extra. For example::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_engine_session_timeouts_postgres.py

It works in a scratch database that it creates and drops. In CI the
``postgres-release-gate`` job sets the URL and fails if the test is skipped.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from inator_backend_kit import EngineConfig, create_async_session_bundle

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
# The scratch database's own defaults, which an unset timeout must keep.
DATABASE_STATEMENT_TIMEOUT = "42s"
DATABASE_IDLE_TIMEOUT = "43s"

pytestmark = [
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
    ),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def database_url() -> AsyncIterator[URL]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"session_timeouts_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
            await connection.execute(
                text(
                    f'ALTER DATABASE "{name}" SET statement_timeout = '
                    f"'{DATABASE_STATEMENT_TIMEOUT}'"
                )
            )
            await connection.execute(
                text(
                    f'ALTER DATABASE "{name}" SET idle_in_transaction_session_timeout = '
                    f"'{DATABASE_IDLE_TIMEOUT}'"
                )
            )
        try:
            yield make_url(POSTGRES_URL).set(database=name)
        finally:
            async with server.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        await server.dispose()


def _sqlstate(error: DBAPIError) -> str | None:
    return getattr(error.orig, "sqlstate", None)


async def test_a_statement_longer_than_the_timeout_is_cancelled(
    database_url: URL,
) -> None:
    bundle = create_async_session_bundle(
        database_url,
        config=EngineConfig(statement_timeout_seconds=0.2),
    )
    try:
        async with bundle.session_factory() as session:
            started = time.monotonic()
            with pytest.raises(DBAPIError) as raised:
                await session.execute(text("SELECT pg_sleep(5)"))
            elapsed = time.monotonic() - started

        assert _sqlstate(raised.value) == "57014"  # query_canceled
        assert elapsed < 4
    finally:
        await bundle.dispose()


async def test_an_idle_in_transaction_session_is_terminated(
    database_url: URL,
) -> None:
    bundle = create_async_session_bundle(
        database_url,
        config=EngineConfig(idle_in_transaction_session_timeout_seconds=0.3),
    )
    observer = create_async_engine(database_url, isolation_level="AUTOCOMMIT")
    try:
        async with bundle.session_factory() as session:
            backend_pid = (
                await session.execute(text("SELECT pg_backend_pid()"))
            ).scalar_one()
            # The transaction stays open, doing nothing, past the timeout.
            await asyncio.sleep(1.5)

            async with observer.connect() as connection:
                still_there = (
                    await connection.execute(
                        text("SELECT count(*) FROM pg_stat_activity WHERE pid = :pid"),
                        {"pid": backend_pid},
                    )
                ).scalar_one()
            assert still_there == 0

            with pytest.raises(DBAPIError):
                await session.execute(text("SELECT 1"))
    finally:
        await observer.dispose()
        await bundle.dispose()


async def test_the_timeouts_survive_a_rolled_back_first_transaction(
    database_url: URL,
) -> None:
    # One pooled connection, so the second checkout reuses the first.
    bundle = create_async_session_bundle(
        database_url,
        config=EngineConfig(
            pool_size=1,
            max_overflow=0,
            statement_timeout_seconds=2,
            idle_in_transaction_session_timeout_seconds=3,
        ),
    )
    try:
        async with bundle.session_factory() as session:
            first_pid = (
                await session.execute(text("SELECT pg_backend_pid()"))
            ).scalar_one()
            await session.rollback()

        async with bundle.session_factory() as session:
            pid, statement, idle = (
                await session.execute(
                    text(
                        "SELECT pg_backend_pid(), "
                        "current_setting('statement_timeout'), "
                        "current_setting('idle_in_transaction_session_timeout')"
                    )
                )
            ).one()

        assert pid == first_pid
        assert (statement, idle) == ("2s", "3s")
    finally:
        await bundle.dispose()


async def test_unset_timeouts_leave_the_server_defaults(database_url: URL) -> None:
    bundle = create_async_session_bundle(database_url, config=EngineConfig())
    try:
        async with bundle.session_factory() as session:
            statement, idle = (
                await session.execute(
                    text(
                        "SELECT current_setting('statement_timeout'), "
                        "current_setting('idle_in_transaction_session_timeout')"
                    )
                )
            ).one()

        assert (statement, idle) == (DATABASE_STATEMENT_TIMEOUT, DATABASE_IDLE_TIMEOUT)
    finally:
        await bundle.dispose()
