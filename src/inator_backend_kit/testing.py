"""Test helpers for applications: databases that behave like production, one
PostgreSQL switch, an in-process HTTP client.

Applications built SQLite engines by hand in their tests, and most of those
engines ran without foreign keys, so a test that orphaned rows passed and
production refused the same write. Each application also invented its own
environment variable for the opt-in PostgreSQL suite and its own ASGI client.

- :func:`sqlite_test_engine` / :func:`sqlite_test_sync_engine`: a file
  database with ``PRAGMA foreign_keys=ON`` on every connection, as the
  application's own engine has. A file, not ``:memory:``: SQLAlchemy 2.1
  invalidates a connection whose statement is cancelled, and an in-memory
  database would vanish with it.
- PostgreSQL: one variable, ``INATOR_TEST_POSTGRES_URL`` (a server URL,
  any driver). Load the plugin with ``pytest_plugins =
  ["inator_backend_kit.testing"]`` in ``conftest.py``; the ``postgres_url``
  fixture skips without the variable, and ``postgres_database`` gives each
  test a scratch database it drops afterwards. With
  ``INATOR_TEST_POSTGRES_REQUIRED=1`` (set it in CI) a missing URL fails the
  test instead of skipping it.
- :func:`asgi_client` and :func:`sign_in`: an ``httpx.AsyncClient`` on the
  app in process, with the ``Origin`` header the kit's browser sessions
  require, and the bearer header of a signed-in user.

Needs the ``testing`` extra (pytest, httpx, aiosqlite).
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from .env import env_bool

POSTGRES_URL_ENV = "INATOR_TEST_POSTGRES_URL"
POSTGRES_REQUIRED_ENV = "INATOR_TEST_POSTGRES_REQUIRED"
DEFAULT_TEST_ORIGIN = "https://app.test"


def _configure_test_sqlite(engine: sa.Engine) -> None:
    # Foreign keys as PostgreSQL enforces them; no fsync per commit, since a
    # test database is thrown away (movie's suite: 30-45 s -> 14 s).
    @sa.event.listens_for(engine, "connect")
    def _test_pragmas(dbapi_connection: Any, _record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA synchronous=OFF")
        finally:
            cursor.close()


def sqlite_test_engine(path: str | Path, **engine_options: Any) -> AsyncEngine:
    """An aiosqlite engine on the file ``path``: foreign keys enforced, no fsync."""

    engine = create_async_engine(f"sqlite+aiosqlite:///{Path(path)}", **engine_options)
    _configure_test_sqlite(engine.sync_engine)
    return engine


def sqlite_test_sync_engine(path: str | Path, **engine_options: Any) -> sa.Engine:
    """A pysqlite engine on the file ``path``: foreign keys enforced, no fsync."""

    engine = sa.create_engine(f"sqlite:///{Path(path)}", **engine_options)
    _configure_test_sqlite(engine)
    return engine


def postgres_test_url(environ: Mapping[str, str] | None = None) -> str | None:
    """``INATOR_TEST_POSTGRES_URL``, or None when it is unset or blank."""

    source = os.environ if environ is None else environ
    value = source.get(POSTGRES_URL_ENV, "").strip()
    return value or None


def _postgres_url_or_skip() -> str:
    url = postgres_test_url()
    if url is not None:
        return url
    message = f"{POSTGRES_URL_ENV} is not set"
    if env_bool(POSTGRES_REQUIRED_ENV, False):
        pytest.fail(f"{message}, but {POSTGRES_REQUIRED_ENV} requires PostgreSQL")
    pytest.skip(message)


async def _admin_execute(server: URL, statement: str) -> None:
    if server.get_dialect().is_async:
        engine = create_async_engine(server, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as connection:
                await connection.execute(sa.text(statement))
        finally:
            await engine.dispose()
        return
    sync_engine = sa.create_engine(server, isolation_level="AUTOCOMMIT")
    try:
        with sync_engine.connect() as connection:
            connection.execute(sa.text(statement))
    finally:
        sync_engine.dispose()


@pytest.fixture
def postgres_url() -> str:
    """The PostgreSQL server URL; skips (or fails, when required) without it."""

    return _postgres_url_or_skip()


@pytest.fixture
def postgres_database(postgres_url: str) -> Iterator[str]:
    """A fresh, empty database on that server for one test, dropped after it."""

    server = make_url(postgres_url)
    name = f"inator_test_{secrets.token_hex(6)}"
    asyncio.run(_admin_execute(server, f'CREATE DATABASE "{name}"'))
    try:
        yield server.set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(_admin_execute(server, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


def asgi_client(
    app: Any,
    *,
    origin: str | None = DEFAULT_TEST_ORIGIN,
    headers: Mapping[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 50000),
    raise_app_exceptions: bool = True,
) -> httpx.AsyncClient:
    """An ``httpx.AsyncClient`` that calls ``app`` in process at ``origin``.

    The base URL is ``origin`` and every request carries it as ``Origin``,
    so the kit's browser-session checks accept it when the app's public
    origin matches. ``client`` is the peer address rate limiters see.
    """

    base_url = origin or DEFAULT_TEST_ORIGIN
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(
            app=app, client=client, raise_app_exceptions=raise_app_exceptions
        ),
        base_url=base_url,
        headers={**({"Origin": origin} if origin else {}), **dict(headers or {})},
    )


async def sign_in(
    client: httpx.AsyncClient,
    username: str,
    password: str,
    *,
    path: str = "/api/auth/login",
) -> dict[str, str]:
    """Sign in through the kit's login route; the ``Authorization`` header to send.

    With browser sessions the refresh cookie stays in ``client``'s jar.
    """

    answer = await client.post(path, json={"username": username, "password": password})
    if answer.status_code != 200:
        raise AssertionError(f"sign-in failed: {answer.status_code} {answer.text}")
    return {"Authorization": f"Bearer {answer.json()['access_token']}"}


__all__ = [
    "DEFAULT_TEST_ORIGIN",
    "POSTGRES_REQUIRED_ENV",
    "POSTGRES_URL_ENV",
    "asgi_client",
    "postgres_database",
    "postgres_test_url",
    "postgres_url",
    "sign_in",
    "sqlite_test_engine",
    "sqlite_test_sync_engine",
]
