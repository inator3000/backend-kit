"""Daily notices on PostgreSQL: two looks at once (two replicas, or a
restart that overlaps the old process) tell each workspace's day once.
Skipped without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from test_notifications_daily import DEC, Base, DailyState, Notification, Teller, an_account, daily, notifier, utc

pytest_plugins = ["inator_backend_kit.testing"]


@pytest_asyncio.fixture
async def pg(postgres_database: str) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(make_url(postgres_database).set(drivername="postgresql+asyncpg"), pool_size=8)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


class SlowTeller(Teller):
    """Holds its transaction open a moment, so the two looks overlap."""

    async def __call__(self, db: Any, notifier: Any, **kw: Any) -> bool:
        told = await super().__call__(db, notifier, **kw)
        await asyncio.sleep(0.1)
        return told


@pytest.mark.asyncio
async def test_two_looks_at_once_tell_each_workspace_once(pg) -> None:
    teller = SlowTeller()
    d = daily(teller)
    for _ in range(3):
        await an_account(pg, workspaces=("Home", "Office"))
    at: datetime = utc(2026, 12, 3, 7, 5)  # 09:05 in Kyiv
    n = notifier(d)

    first, second = await asyncio.gather(d.run(n, pg, now=at), d.run(n, pg, now=at))

    assert first + second == 6
    async with pg() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(Notification)) == 6
        days = (await session.execute(sa.select(DailyState.last_sent_on))).scalars()
        assert list(days) == [DEC] * 6
