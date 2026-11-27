"""Withdrawing a notification that became wrong (an alarm that cleared): it
leaves the devices it reached, never rings where it has not yet, and stays
in the inbox marked withdrawn and read.

SQLite, one worker; the push sender is a fake that records what it was asked
to show and to withdraw.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from inator_backend_kit.notifications import DeliveryWorker, QuietHours
from inator_backend_kit.testing import sqlite_test_engine
from test_notifications import (
    T0,
    Base,
    NotificationDelivery,
    Report,
    a_user,
    app_for,
    client,
    notifier,
    tell,
)

ALARM = "coffee-alarm:m1:water"


@dataclass
class FakePush:
    """Answers each send or withdraw with the next report (default: one device took it)."""

    answers: list[Report] = field(default_factory=list)
    shown: list[dict[str, Any]] = field(default_factory=list)
    withdrawn: list[tuple[Any, str]] = field(default_factory=list)
    during_send: Any = None

    async def send(
        self, user_id: Any, title: str, body: str = "", **options: Any
    ) -> Report:
        self.shown.append({"user": user_id, "title": title, "body": body, **options})
        if self.during_send is not None:
            await self.during_send()
        return self.answers.pop(0) if self.answers else Report(delivered=1)

    async def withdraw(self, user_id: Any, tag: str, **options: Any) -> Report:
        self.withdrawn.append((user_id, tag))
        return self.answers.pop(0) if self.answers else Report(delivered=1)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    engine = sqlite_test_engine(tmp_path / "withdraw.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def withdraw(sessions, n, user: UUID, tag: str = ALARM, now=T0) -> int:
    async with sessions() as session, session.begin():
        return await n.withdraw(session, user_id=user, tag=tag, now=now)


async def push_rows(sessions) -> list[Any]:
    async with sessions() as session:
        query = sa.select(NotificationDelivery).where(
            NotificationDelivery.channel == "push"
        )
        return list((await session.execute(query)).scalars())


@pytest.mark.asyncio
async def test_a_withdrawn_alarm_leaves_the_devices_it_reached_and_stays_in_the_inbox(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    told = await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    assert await worker.run_once(T0) == 1
    assert [shown["tag"] for shown in push.shown] == [ALARM]

    assert await withdraw(db, n, user, now=T0 + timedelta(minutes=3)) == 1
    assert await worker.run_once(T0 + timedelta(minutes=3)) == 1
    assert push.withdrawn == [(user, ALARM)]
    assert len(push.shown) == 1
    [row] = await push_rows(db)
    assert (row.status, row.available_at) == ("sent", None)
    async with db() as session:
        [item] = (await n.page(session, user)).items
        assert item.id == told
        assert item.withdrawn_at is not None and item.read_at is not None
        assert await n.unread(session, user) == 0
    # Withdrawing again changes nothing and retracts nothing more.
    assert await withdraw(db, n, user, now=T0 + timedelta(minutes=4)) == 0
    assert await worker.run_once(T0 + timedelta(minutes=4)) == 0
    assert push.withdrawn == [(user, ALARM)]


@pytest.mark.asyncio
async def test_an_unread_inbox_item_withdrawn_stops_counting_in_the_bell(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", tag=ALARM)
    async with db() as session:
        assert await n.unread(session, user) == 1
    assert await withdraw(db, n, user) == 1
    async with db() as session:
        assert await n.unread(session, user) == 0


@pytest.mark.asyncio
async def test_a_push_not_sent_yet_never_rings_once_withdrawn(db) -> None:
    n = notifier()
    user = await a_user(db)
    async with db() as session, session.begin():
        await n.set_quiet_hours(
            session, user, QuietHours(time(10, 0), time(12, 0), "UTC")
        )
    # Told inside quiet hours: the push waits for 12:00.
    await tell(
        db,
        n,
        user,
        "alarm:1",
        event="maintenance.digest",
        tag=ALARM,
        now=T0.replace(hour=10),
    )
    assert await withdraw(db, n, user, now=T0.replace(hour=11)) == 1
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    assert await worker.run_once(T0.replace(hour=12, minute=1)) == 1
    assert push.shown == [] and push.withdrawn == []
    [row] = await push_rows(db)
    assert (row.status, row.last_error, row.available_at) == (
        "skipped",
        "withdrawn",
        None,
    )


@pytest.mark.asyncio
async def test_withdraw_touches_only_the_users_own_notifications_with_that_tag(
    db,
) -> None:
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    await tell(db, n, me, "alarm:1", tag=ALARM)
    await tell(db, n, me, "alarm:2", tag="coffee-alarm:m1:beans")
    await tell(db, n, me, "due:1")
    await tell(db, n, other, "alarm:1", tag=ALARM)
    assert await withdraw(db, n, me) == 1
    async with db() as session:
        mine = {
            item.dedupe_key: item.withdrawn_at
            for item in (await n.page(session, me)).items
        }
        [theirs] = (await n.page(session, other)).items
    assert mine["alarm:1"] is not None
    assert mine["alarm:2"] is None and mine["due:1"] is None
    assert theirs.withdrawn_at is None


@pytest.mark.asyncio
async def test_a_withdraw_is_sent_at_once_in_quiet_hours_and_days_later(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    await worker.run_once(T0)
    later = T0 + timedelta(days=3)
    async with db() as session, session.begin():
        await n.set_quiet_hours(
            session, user, QuietHours(time(0, 0), time(23, 59), "UTC")
        )
    await withdraw(db, n, user, now=later)
    assert await worker.run_once(later) == 1
    assert push.withdrawn == [(user, ALARM)]


@pytest.mark.asyncio
async def test_a_withdraw_retried_after_a_newer_push_with_the_tag_was_shown_leaves_it(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push, backoff=lambda attempts: 60.0)
    await worker.run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    push.answers = [Report(failed=1)]
    await worker.run_once(T0 + timedelta(minutes=1))
    # The alarm stood again and its push was shown before the withdraw's
    # retry: it replaced the old one on the devices, and the retry must not
    # close it.
    await tell(
        db,
        n,
        user,
        "alarm:2",
        event="maintenance.digest",
        tag=ALARM,
        now=T0 + timedelta(seconds=90),
    )
    await worker.run_once(T0 + timedelta(seconds=90))
    await worker.run_once(T0 + timedelta(minutes=3))
    assert push.withdrawn == [(user, ALARM)]  # the refused attempt only
    assert [shown["tag"] for shown in push.shown] == [ALARM, ALARM]
    assert all(row.available_at is None for row in await push_rows(db))


@pytest.mark.asyncio
async def test_a_withdraw_the_push_services_refuse_is_tried_again(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push, backoff=lambda attempts: 60.0)
    await worker.run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    push.answers = [Report(failed=1)]
    assert await worker.run_once(T0 + timedelta(minutes=1)) == 0
    assert await worker.run_once(T0 + timedelta(minutes=3)) == 1
    assert push.withdrawn == [(user, ALARM), (user, ALARM)]


@pytest.mark.asyncio
async def test_a_push_in_flight_while_it_is_withdrawn_is_still_retracted(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)

    async def cleared_meanwhile() -> None:
        await withdraw(db, n, user, now=T0)

    push = FakePush(during_send=cleared_meanwhile)
    worker = DeliveryWorker(n, db, push)
    await worker.run_once(T0)
    push.during_send = None
    assert await worker.run_once(T0 + timedelta(seconds=1)) == 1
    assert push.withdrawn == [(user, ALARM)]


@pytest.mark.asyncio
async def test_the_inbox_route_says_when_a_notification_was_withdrawn(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", tag=ALARM)
    await tell(db, n, user, "due:1", now=T0 + timedelta(minutes=1))
    await withdraw(db, n, user, now=T0 + timedelta(minutes=2))
    async with client(app_for(db, n), user) as http:
        items = (await http.get("/notifications")).json()["items"]
    assert [(item["title"], item["withdrawn_at"] is not None) for item in items] == [
        ("Change the filter", False),
        ("Change the filter", True),
    ]


@pytest.mark.asyncio
async def test_a_newer_notification_still_queued_does_not_save_the_old_push_from_its_withdraw(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    await worker.run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    async with db() as session, session.begin():
        await n.set_quiet_hours(
            session, user, QuietHours(time(9, 2), time(12, 0), "UTC")
        )
    # The alarm stands again inside quiet hours: its push waits for 12:00,
    # so nothing has replaced the first one on the devices yet.
    await tell(
        db,
        n,
        user,
        "alarm:2",
        event="maintenance.digest",
        tag=ALARM,
        now=T0 + timedelta(minutes=2),
    )
    await worker.run_once(T0 + timedelta(minutes=3))
    assert push.withdrawn == [(user, ALARM)]
    assert len(push.shown) == 1


@pytest.mark.asyncio
async def test_an_alarm_standing_past_the_delivery_retention_still_leaves_the_devices(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    await worker.run_once(T0)
    later = T0 + timedelta(days=15)
    async with db() as session, session.begin():
        await n.prune(session, now=later)
    # The untagged push's closed row went; the standing alarm's stays.
    assert len(await push_rows(db)) == 1
    assert await withdraw(db, n, user, now=later) == 1
    assert await worker.run_once(later) == 1
    assert push.withdrawn == [(user, ALARM)]


@pytest.mark.asyncio
async def test_a_withdraw_refused_to_the_last_attempt_ends_closed_and_still_sent(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    worker = DeliveryWorker(n, db, push, max_attempts=2, backoff=lambda attempts: 60.0)
    await worker.run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    push.answers = [Report(failed=1), Report(failed=1)]
    await worker.run_once(T0 + timedelta(minutes=1))
    await worker.run_once(T0 + timedelta(minutes=3))
    [row] = await push_rows(db)
    assert (row.status, row.available_at) == ("sent", None)
    assert "did not take the withdraw" in row.last_error


# -- an event's push lifetime and urgency (cookinator: "coffee is ready") ----


def test_an_events_push_lifetime_and_urgency_are_checked() -> None:
    from inator_backend_kit.notifications import NotificationEvent

    with pytest.raises(ValueError, match="push_ttl"):
        NotificationEvent("coffee.ready", "Coffee is ready", push_ttl=-1)
    with pytest.raises(ValueError, match="push_urgency"):
        NotificationEvent("coffee.ready", "Coffee is ready", push_urgency="urgent")


@pytest.mark.asyncio
async def test_a_push_goes_with_its_events_lifetime_and_urgency_and_not_after_it(
    db,
) -> None:
    from inator_backend_kit.notifications import (
        Channel,
        EventRegistry,
        NotificationEvent,
        NotificationTables,
        Notifier,
    )
    from test_notifications import (
        NotificationPreference,
        NotificationSettings,
    )
    from test_notifications import (
        Notification as NotificationRow,
    )

    events = EventRegistry(
        [
            NotificationEvent(
                "coffee.ready",
                "Coffee is ready",
                defaults={Channel.PUSH: True},
                push_ttl=15 * 60,
                push_urgency="high",
            ),
            NotificationEvent("coffee.digest", "Digest", defaults={Channel.PUSH: True}),
        ]
    )
    tables = NotificationTables(
        NotificationRow,
        NotificationDelivery,
        NotificationPreference,
        NotificationSettings,
    )
    n = Notifier(events, tables, available=(Channel.INBOX, Channel.PUSH))
    user = await a_user(db)
    await tell(db, n, user, "ready:1", event="coffee.ready")
    await tell(db, n, user, "digest:1", event="coffee.digest")
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    await worker.run_once(T0)
    [ready, digest] = sorted(push.shown, key=lambda shown: "ttl" not in shown)
    assert (ready["ttl"], ready["urgency"]) == (900, "high")  # sent at once: all of it
    assert "ttl" not in digest and "urgency" not in digest
    assert len(push.shown) == 2

    # Held past its lifetime (quiet hours): not worth sending any more.
    async with db() as session, session.begin():
        await n.set_quiet_hours(
            session, user, QuietHours(time(9, 0), time(10, 0), "UTC")
        )
    await tell(db, n, user, "ready:2", event="coffee.ready", now=T0.replace(minute=5))
    shown_before = len(push.shown)
    assert await worker.run_once(T0.replace(hour=10, minute=1)) == 1
    assert len(push.shown) == shown_before
    rows = [row for row in await push_rows(db) if row.last_error == "stale"]
    assert len(rows) == 1


def _coffee_notifier(**ready: Any):
    from inator_backend_kit.notifications import (
        Channel,
        EventRegistry,
        NotificationEvent,
        NotificationTables,
        Notifier,
    )
    from test_notifications import Notification as NotificationRow
    from test_notifications import NotificationPreference, NotificationSettings

    events = EventRegistry(
        [
            NotificationEvent(
                "coffee.ready",
                "Coffee is ready",
                defaults={Channel.PUSH: True},
                **ready,
            )
        ]
    )
    tables = NotificationTables(
        NotificationRow,
        NotificationDelivery,
        NotificationPreference,
        NotificationSettings,
    )
    return Notifier(events, tables, available=(Channel.INBOX, Channel.PUSH))


@pytest.mark.asyncio
async def test_a_push_sent_late_goes_with_what_is_left_of_its_lifetime(db) -> None:
    n = _coffee_notifier(push_ttl=900)
    user = await a_user(db)
    await tell(db, n, user, "ready:1", event="coffee.ready")
    push = FakePush(answers=[Report(failed=1)])
    worker = DeliveryWorker(n, db, push, backoff=lambda attempts: 14 * 60.0)
    await worker.run_once(T0)
    await worker.run_once(T0 + timedelta(minutes=14))
    assert [shown["ttl"] for shown in push.shown] == [900, 60]


@pytest.mark.asyncio
async def test_a_now_or_never_push_goes_with_no_lifetime_rather_than_never(db) -> None:
    n = _coffee_notifier(push_ttl=0)
    user = await a_user(db)
    await tell(db, n, user, "ready:1", event="coffee.ready")
    push = FakePush()
    assert await DeliveryWorker(n, db, push).run_once(T0 + timedelta(seconds=1)) == 1
    assert [shown["ttl"] for shown in push.shown] == [0]


@pytest.mark.asyncio
async def test_a_newer_push_shown_while_the_old_ones_withdraw_was_out_is_shown_again(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    await DeliveryWorker(n, db, push).run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    await tell(
        db,
        n,
        user,
        "alarm:2",
        event="maintenance.digest",
        tag=ALARM,
        now=T0 + timedelta(minutes=2),
    )
    replica_a = DeliveryWorker(n, db, push, batch=1)
    replica_b = DeliveryWorker(n, db, push, batch=1)
    real_withdraw = push.withdraw

    async def withdraw_while_b_shows_the_newer_one(
        user_id: Any, tag: str, **options: Any
    ) -> Report:
        # A checked (alarm:2 not shown yet); B shows it before A's withdraw lands.
        assert await replica_b.run_once(T0 + timedelta(minutes=3)) == 1
        return await real_withdraw(user_id, tag, **options)

    push.withdraw = withdraw_while_b_shows_the_newer_one  # type: ignore[method-assign]
    assert await replica_a.run_once(T0 + timedelta(minutes=3)) == 1
    push.withdraw = real_withdraw  # type: ignore[method-assign]
    assert push.withdrawn == [(user, ALARM)]
    assert await replica_a.run_once(T0 + timedelta(minutes=3, seconds=1)) == 1
    # The device's last word on the tag is the standing alarm.
    assert [shown["tag"] for shown in push.shown] == [ALARM, ALARM, ALARM]


@pytest.mark.asyncio
async def test_a_newer_push_closed_without_showing_while_the_withdraw_was_out_stays_closed(
    db,
) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "alarm:1", event="maintenance.digest", tag=ALARM)
    push = FakePush()
    await DeliveryWorker(n, db, push).run_once(T0)
    await withdraw(db, n, user, now=T0 + timedelta(minutes=1))
    await tell(
        db,
        n,
        user,
        "alarm:2",
        event="maintenance.digest",
        tag=ALARM,
        now=T0 + timedelta(minutes=2),
    )
    real_withdraw = push.withdraw

    async def withdraw_while_the_newer_one_is_closed_skipped(
        user_id: Any, tag: str, **options: Any
    ) -> Report:
        # Another replica closes alarm:2's push without showing it (turned off, stale).
        async with db() as session, session.begin():
            await session.execute(
                sa.update(NotificationDelivery)
                .where(
                    NotificationDelivery.channel == "push",
                    NotificationDelivery.status != "sent",
                )
                .values(status="skipped", available_at=None)
            )
        return await real_withdraw(user_id, tag, **options)

    push.withdraw = withdraw_while_the_newer_one_is_closed_skipped  # type: ignore[method-assign]
    assert (
        await DeliveryWorker(n, db, push, batch=1).run_once(T0 + timedelta(minutes=3))
        == 1
    )
    push.withdraw = real_withdraw  # type: ignore[method-assign]
    assert push.withdrawn == [(user, ALARM)]
    assert await DeliveryWorker(n, db, push).run_once(T0 + timedelta(minutes=4)) == 0
    assert [shown["tag"] for shown in push.shown] == [ALARM]
    assert sorted(row.status for row in await push_rows(db)) == ["sent", "skipped"]
