"""PostgreSQL proof that validated timezone names are names the server knows.

Python resolves zone files that are not locations (``localtime``,
``posixrules``), which some PostgreSQL builds refuse and others accept, and it
can carry newer tzdata than the server. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL; asyncpg
is in the locked ``test`` extra::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_datetimes_postgres.py

It only reads. In CI the ``postgres-release-gate`` job sets the URL and fails
if the test is skipped.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from zoneinfo import available_timezones

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from inator_backend_kit import (
    IANA_TIMEZONE_ALIASES,
    InvalidTimezoneError,
    canonical_timezone_name,
    postgres_timezone_names,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
    ),
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture
async def connection() -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(POSTGRES_URL)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


async def _server_accepts(connection: AsyncConnection, name: str) -> bool:
    # The shape movieinator's calendar uses: timezone(name, instant)::date.
    try:
        async with connection.begin_nested():
            await connection.execute(
                text("SELECT CAST(timezone(:name, now()) AS date)"),
                {"name": name},
            )
    except DBAPIError:
        return False
    return True


async def test_every_accepted_name_works_in_postgresql(
    connection: AsyncConnection,
) -> None:
    known = await postgres_timezone_names(connection)
    candidates = sorted(available_timezones() | IANA_TIMEZONE_ALIASES.keys())

    accepted = []
    for name in candidates:
        try:
            accepted.append(canonical_timezone_name(name, known_names=known))
        except InvalidTimezoneError:
            continue
    refused = [
        name for name in accepted if not await _server_accepts(connection, name)
    ]

    assert len(accepted) > 400
    assert refused == []


# Zone files Python can load on some host that are not locations.
_NON_LOCATION_FILES = (
    "localtime",
    "posixrules",
    "Factory",
    "posix/Europe/Kyiv",
    "right/UTC",
)


async def test_non_location_names_stay_refused_with_this_servers_names(
    connection: AsyncConnection,
) -> None:
    # Servers differ: the PostgreSQL 17 alpine image refuses localtime
    # (movieinator B-P2-1: ?time_zone=localtime was a 500) but knows
    # posixrules; Debian's PostgreSQL 18 reads the system tzdata and lists
    # localtime, posixrules and Factory in pg_timezone_names. None of them is
    # a location, so the names a server reports must not let one through.
    known = await postgres_timezone_names(connection)

    for name in _NON_LOCATION_FILES:
        with pytest.raises(InvalidTimezoneError):
            canonical_timezone_name(name, known_names=known)
