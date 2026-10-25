"""``inator_backend_kit.testing``: test databases behave like production, and
the PostgreSQL opt-in has one switch that CI can make mandatory.

Applications' hand-built SQLite engines mostly ran without foreign keys
(one fuzz showed 3 failures in 4000 where foreign keys showed 94), and seven
different environment variables enabled their PostgreSQL suites.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from inator_backend_kit.testing import (
    asgi_client,
    postgres_test_url,
    sign_in,
    sqlite_test_engine,
    sqlite_test_sync_engine,
)

pytest_plugins = ["pytester"]

_SCHEMA = (
    "CREATE TABLE parent (id INTEGER PRIMARY KEY)",
    "CREATE TABLE child (id INTEGER PRIMARY KEY, "
    "parent_id INTEGER NOT NULL REFERENCES parent(id))",
)


def test_the_sync_engine_refuses_an_orphan(tmp_path: Path) -> None:
    engine = sqlite_test_sync_engine(tmp_path / "test.sqlite3")
    try:
        with engine.begin() as connection:
            for statement in _SCHEMA:
                connection.execute(sa.text(statement))
        with pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
            with engine.begin() as connection:
                connection.execute(sa.text("INSERT INTO child VALUES (1, 99)"))
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_the_async_engine_refuses_an_orphan(tmp_path: Path) -> None:
    engine = sqlite_test_engine(tmp_path / "test.sqlite3")
    try:
        async with engine.begin() as connection:
            for statement in _SCHEMA:
                await connection.execute(sa.text(statement))
        with pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
            async with engine.begin() as connection:
                await connection.execute(sa.text("INSERT INTO child VALUES (1, 99)"))
    finally:
        await engine.dispose()


# Movie #87 (Rei): file test databases synced every commit to disk; movie's
# backend suite took 30-45 s instead of 14 s. A test database is thrown away,
# so a commit need not survive a power cut.
def test_the_sync_engine_does_not_wait_for_the_disk(tmp_path: Path) -> None:
    engine = sqlite_test_sync_engine(tmp_path / "test.sqlite3")
    try:
        with engine.connect() as connection:
            assert connection.execute(sa.text("PRAGMA synchronous")).scalar() == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_the_async_engine_does_not_wait_for_the_disk(tmp_path: Path) -> None:
    engine = sqlite_test_engine(tmp_path / "test.sqlite3")
    try:
        async with engine.connect() as connection:
            assert (await connection.execute(sa.text("PRAGMA synchronous"))).scalar() == 0
    finally:
        await engine.dispose()


_POSTGRES_TEST = """
pytest_plugins = ["inator_backend_kit.testing"]


def test_needs_postgres(postgres_url):
    assert postgres_url
"""


def test_without_the_url_a_postgres_test_skips(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("INATOR_TEST_POSTGRES_URL", raising=False)
    monkeypatch.delenv("INATOR_TEST_POSTGRES_REQUIRED", raising=False)
    pytester.makepyfile(_POSTGRES_TEST)

    pytester.runpytest("-p", "no:cacheprovider", "-p", "no:asyncio").assert_outcomes(skipped=1)


def test_when_required_a_missing_url_fails_instead_of_skipping(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A CI job whose service URL went missing used to pass with every
    # PostgreSQL test skipped.
    monkeypatch.delenv("INATOR_TEST_POSTGRES_URL", raising=False)
    monkeypatch.setenv("INATOR_TEST_POSTGRES_REQUIRED", "1")
    pytester.makepyfile(_POSTGRES_TEST)

    result = pytester.runpytest("-p", "no:cacheprovider", "-p", "no:asyncio")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*INATOR_TEST_POSTGRES_REQUIRED requires PostgreSQL*"])


def test_a_blank_url_counts_as_unset() -> None:
    assert postgres_test_url({"INATOR_TEST_POSTGRES_URL": "  "}) is None
    assert postgres_test_url(
        {"INATOR_TEST_POSTGRES_URL": "postgresql+psycopg2://x/y"}
    ) == ("postgresql+psycopg2://x/y")


@pytest.mark.parametrize(
    "configured",
    [
        "postgresql://postgres:secret@127.0.0.1:5432/postgres",
        " postgresql://postgres:secret@[::1]:5432/postgres ",
    ],
)
def test_a_url_without_a_driver_gets_one_the_tests_can_load(configured: str) -> None:
    # SQLAlchemy's default PostgreSQL driver is psycopg 3, which the fleet
    # does not install: a plain URL used to fail every test on its import.
    url = postgres_test_url({"INATOR_TEST_POSTGRES_URL": configured})

    assert url is not None
    loaded = make_url(url)
    assert loaded.get_dialect().driver == "asyncpg"
    assert (loaded.username, loaded.password, loaded.database) == (
        "postgres",
        "secret",
        "postgres",
    )
    assert loaded.host == make_url(configured.strip()).host


@pytest.mark.asyncio
async def test_the_client_signs_in_through_the_browser_session_origin_check(
    tmp_path: Path,
) -> None:
    from test_kit_route_refusals import _deploy
    from test_password_change import ORIGIN, PASSWORD, add_user

    deployment = await _deploy(tmp_path)
    try:
        await add_user(deployment)
        async with asgi_client(deployment.app, origin=ORIGIN) as client:
            headers = await sign_in(client, "asuka", PASSWORD)
            me = await client.get("/api/auth/me", headers=headers)
        async with asgi_client(deployment.app, origin="https://elsewhere.test") as foreign:
            with pytest.raises(AssertionError, match="sign-in failed: 403"):
                await sign_in(foreign, "asuka", PASSWORD)
    finally:
        await deployment.engine.dispose()

    assert me.status_code == 200, me.text
