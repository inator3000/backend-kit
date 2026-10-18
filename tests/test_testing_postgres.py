"""``postgres_database``: a scratch database per test on the server
``INATOR_TEST_POSTGRES_URL`` names, dropped afterwards. Skipped without it;
CI's PostgreSQL job runs it."""

from __future__ import annotations

import os

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from inator_backend_kit.testing import create_test_database, drop_test_database

pytest_plugins = ["inator_backend_kit.testing"]

_seen: list[str] = []


@pytest.mark.asyncio
@pytest.mark.parametrize("round_", [1, 2])
async def test_each_test_gets_an_empty_database_of_its_own(
    postgres_database: str, round_: int
) -> None:
    url = make_url(postgres_database)
    engine = create_async_engine(url.set(drivername="postgresql+asyncpg"))
    try:
        async with engine.begin() as connection:
            tables = await connection.scalar(
                sa.text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
            )
            await connection.execute(sa.text("CREATE TABLE left_behind (id int)"))
    finally:
        await engine.dispose()

    assert tables == 0
    assert url.database not in _seen
    _seen.append(url.database)


def test_the_scratch_databases_are_dropped(postgres_url: str) -> None:
    engine = sa.create_engine(
        make_url(postgres_url).set(drivername="postgresql+psycopg2")
    )
    try:
        with engine.connect() as connection:
            left = connection.scalar(
                sa.text("SELECT count(*) FROM pg_database WHERE datname = ANY(:names)"),
                {"names": _seen},
            )
    finally:
        engine.dispose()

    assert len(_seen) == 2
    assert left == 0


# A server initialised with the C locale (initdb --no-locale); CI runs one as
# a second service. Without it, the test below skips.
C_LOCALE_POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_C_LOCALE_POSTGRES_URL", "")


def _locale_of(url: str) -> tuple[bool, str]:
    engine = sa.create_engine(make_url(url).set(drivername="postgresql+psycopg2"))
    try:
        with engine.connect() as connection:
            return tuple(
                connection.execute(
                    sa.text(
                        "SELECT lower(chr(196)) = chr(228), datctype FROM pg_database "
                        "WHERE datname = current_database()"
                    )
                ).one()
            )
    finally:
        engine.dispose()


def test_a_scratch_database_keeps_a_server_default_that_folds_unicode(
    postgres_url: str,
) -> None:
    template = _locale_of(make_url(postgres_url).set(database="template1").render_as_string(hide_password=False))
    database = create_test_database(postgres_url)
    try:
        assert _locale_of(database) == template
    finally:
        drop_test_database(database)
    assert template[0], "the CI server's default locale folds Unicode"


def test_on_a_c_locale_server_the_scratch_database_still_folds_unicode() -> None:
    if not C_LOCALE_POSTGRES_URL:
        pytest.skip("INATOR_BACKEND_KIT_TEST_C_LOCALE_POSTGRES_URL is not set")
    server = make_url(C_LOCALE_POSTGRES_URL)
    assert _locale_of(
        server.set(database="template1").render_as_string(hide_password=False)
    ) == (False, "C")

    database = create_test_database(server)
    try:
        folds, ctype = _locale_of(database)
    finally:
        drop_test_database(database)

    assert folds
    assert ctype not in {"C", "POSIX"}


def test_a_database_name_that_needs_quoting_is_refused() -> None:
    with pytest.raises(ValueError, match="plain lowercase"):
        create_test_database("postgresql://postgres@localhost/postgres", 'x"; DROP')
