"""Notifications on PostgreSQL: the same event told by two transactions at
once lands once, and two delivery workers at once show a push once.
Skipped without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.notifications import DeliveryWorker
from test_notifications import T0, Base, FakePush, NotificationDelivery, Report, a_user, notifier

pytest_plugins = ["inator_backend_kit.testing"]


@pytest_asyncio.fixture
async def pg(postgres_database: str) -> AsyncIterator[async_sessionmaker]:
    engine = create_async_engine(
        make_url(postgres_database).set(drivername="postgresql+asyncpg"), pool_size=8
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_the_same_event_told_at_once_by_two_transactions_lands_once(pg) -> None:
    n = notifier()
    user = await a_user(pg)

    async def tell() -> object:
        async with pg() as session, session.begin():
            made = await n.notify(
                session,
                user_id=user,
                event="maintenance.digest",
                title="Digest",
                dedupe_key="digest:1",
                now=T0,
            )
            await asyncio.sleep(0.05)
            return made

    results = await asyncio.gather(tell(), tell())
    assert sum(result is not None for result in results) == 1
    async with pg() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(NotificationDelivery)) == 1


@pytest.mark.asyncio
async def test_two_workers_at_once_show_each_push_once(pg) -> None:
    n = notifier()
    user = await a_user(pg)
    for index in range(20):
        async with pg() as session, session.begin():
            await n.notify(
                session,
                user_id=user,
                event="maintenance.digest",
                title=f"#{index}",
                dedupe_key=f"digest:{index}",
                now=T0,
            )
    push = FakePush(answers=[Report(delivered=1)] * 40)
    workers = [DeliveryWorker(n, pg, push, batch=5) for _ in range(2)]

    async def drain(worker: DeliveryWorker) -> None:
        while await worker.run_once(T0):
            pass

    await asyncio.gather(*(drain(worker) for worker in workers))
    titles = [shown["title"] for shown in push.shown]
    assert sorted(titles) == sorted(f"#{index}" for index in range(20))
