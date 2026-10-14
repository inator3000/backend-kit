"""PostgreSQL proof that a write stuck behind a lock answers 503, not 500.

A request whose statement waits on another transaction's row lock past
``EngineConfig(statement_timeout_seconds=...)`` is cancelled by the server
(SQLSTATE 57014); one that asks for the lock with ``NOWAIT`` gets 55P03.
``setup_inator_app`` answers both with 503 ``database_busy`` and
``Retry-After``, and the pool keeps serving once the lock is gone. Skipped
unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL
whose role may CREATE DATABASE (see test_engine_session_timeouts_postgres.py);
the CI ``postgres-release-gate`` job fails if it is skipped.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, FastAPI
import httpx
import pytest
import pytest_asyncio
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from inator_backend_kit import EngineConfig, create_async_session_bundle, setup_inator_app
from inator_backend_kit.wiring import AuthBundle

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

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
    name = f"database_busy_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        url = make_url(POSTGRES_URL).set(database=name)
        setup = create_async_engine(url)
        try:
            async with setup.begin() as connection:
                await connection.execute(text("CREATE TABLE items (id int PRIMARY KEY, name text)"))
                await connection.execute(text("INSERT INTO items VALUES (1, 'first')"))
        finally:
            await setup.dispose()
        try:
            yield url
        finally:
            async with server.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await server.dispose()


def _app(session_factory) -> FastAPI:
    async def get_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    empty = APIRouter()
    app = FastAPI()

    @app.post("/api/items/1")
    async def rename(nowait: bool = False, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
        lock = "FOR UPDATE NOWAIT" if nowait else "FOR UPDATE"
        await db.execute(text(f"SELECT id FROM items WHERE id = 1 {lock}"))
        await db.execute(text("UPDATE items SET name = 'renamed' WHERE id = 1"))
        await db.commit()
        return {"name": "renamed"}

    setup_inator_app(
        app,
        auth=AuthBundle(empty, empty, empty),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
    )
    return app


@pytest.mark.parametrize("nowait", [False, True], ids=["statement_timeout", "nowait"])
async def test_a_write_behind_a_held_lock_answers_503_and_the_next_one_succeeds(
    database_url: URL, nowait: bool, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING, logger="inator_backend_kit.http_errors")
    bundle = create_async_session_bundle(
        database_url, config=EngineConfig(statement_timeout_seconds=0.5)
    )
    holder = create_async_engine(database_url)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(bundle.session_factory), raise_app_exceptions=False),
            base_url="https://app.test",
        ) as client:
            async with holder.connect() as connection:
                transaction = await connection.begin()
                await connection.execute(text("SELECT id FROM items WHERE id = 1 FOR UPDATE"))
                started = time.monotonic()
                busy = await client.post("/api/items/1", params={"nowait": nowait})
                waited = time.monotonic() - started
                await transaction.rollback()

            after = await client.post("/api/items/1", params={"nowait": nowait})
    finally:
        await holder.dispose()
        await bundle.dispose()

    assert busy.status_code == 503, busy.text
    assert busy.headers["Retry-After"] == "5"
    assert busy.json()["detail"]["code"] == "database_busy"
    assert waited < 4
    # The log tells a statement timeout from a lock_timeout / NOWAIT refusal.
    assert f"SQLSTATE {'55P03' if nowait else '57014'}" in caplog.text
    assert after.status_code == 200, after.text
    assert after.json() == {"name": "renamed"}
