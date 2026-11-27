"""Notifications on PostgreSQL: the same event told by two transactions at
once lands once, two delivery workers at once show a push once, and two
saves of the same part of the preferences at once (two quick toggles, two
tabs) both answer, for each table they write.
Skipped without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.notifications import DeliveryWorker, NtfySender
from test_notifications import (
    T0,
    Base,
    FakePush,
    NotificationDelivery,
    NotificationPreference,
    NotificationSettings,
    Report,
    a_user,
    app_for,
    client,
    notifier,
)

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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "body"),
    [
        ("notification_preferences", {"events": {"maintenance.due": {"push": True}}}),
        (
            "notification_settings",
            {"quiet_hours": {"from": "22:00:00", "to": "07:00:00", "time_zone": "Europe/Kyiv"}},
        ),
        ("notification_settings", {"ntfy": {"url": "https://ntfy.sh/mine", "token": "tk_mine"}}),
    ],
    ids=["events", "quiet_hours", "ntfy"],
)
async def test_two_saves_of_one_part_of_the_preferences_at_once_both_answer(pg, table, body) -> None:
    """Two quick toggles or two tabs: each save writes one table only, so
    each table's own write must take a concurrent first insert."""

    n = notifier()
    user = await a_user(pg)
    async with pg() as session, session.begin():
        # Each insert waits, so both saves find no row before either commits.
        await session.execute(
            sa.text(
                "CREATE OR REPLACE FUNCTION slow_insert() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN PERFORM pg_sleep(0.3); RETURN NEW; END $$"
            )
        )
        await session.execute(
            sa.text(
                f"CREATE TRIGGER slow_insert BEFORE INSERT ON {table} "
                "FOR EACH ROW EXECUTE FUNCTION slow_insert()"
            )
        )
    async with client(app_for(pg, n, ntfy=NtfySender()), user) as http:
        answers = await asyncio.gather(
            http.put("/notifications/preferences", json=body),
            http.put("/notifications/preferences", json=body),
        )
    assert [answer.status_code for answer in answers] == [200, 200], [a.text for a in answers]
    model = NotificationPreference if table == "notification_preferences" else NotificationSettings
    async with pg() as session:
        count = sa.select(sa.func.count()).select_from(model).where(model.user_id == user)
        assert await session.scalar(count) == 1


@pytest.mark.asyncio
async def test_a_withdraw_committing_while_its_push_closes_still_retracts_it(pg) -> None:
    from test_notifications_withdraw import ALARM
    from test_notifications_withdraw import FakePush as WithdrawingPush

    n = notifier()
    user = await a_user(pg)
    async with pg() as session, session.begin():
        await n.notify(
            session,
            user_id=user,
            event="maintenance.digest",
            title="Water tank empty",
            dedupe_key="alarm:1",
            tag=ALARM,
            now=T0,
        )
    updated = asyncio.Event()
    pending: list[asyncio.Task[None]] = []

    async def withdraw_slowly() -> None:
        async with pg() as session, session.begin():
            await n.withdraw(session, user_id=user, tag=ALARM, now=T0)
            updated.set()
            # Still uncommitted while the worker closes the push it just showed.
            await asyncio.sleep(0.3)

    async def cleared_meanwhile() -> None:
        pending.append(asyncio.create_task(withdraw_slowly()))
        await updated.wait()

    push = WithdrawingPush(during_send=cleared_meanwhile)
    worker = DeliveryWorker(n, pg, push)
    await worker.run_once(T0)
    await asyncio.gather(*pending)
    push.during_send = None
    assert await worker.run_once(T0 + timedelta(seconds=1)) == 1
    assert push.withdrawn == [(user, ALARM)]
