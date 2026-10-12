"""``postgres_database``: a scratch database per test on the server
``INATOR_TEST_POSTGRES_URL`` names, dropped afterwards. Skipped without it;
CI's PostgreSQL job runs it."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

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
