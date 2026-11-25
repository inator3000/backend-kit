"""Notifications as a user meets them: what lands in the inbox, what reaches
a device and when, and what the routes let one user see of another's.

SQLite, one worker; nothing dials out (the push sender is a fake that
records what it was asked to show).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import MetadataSchemaContract
from inator_backend_kit.ids import uuid7
from inator_backend_kit.notifications import (
    Channel,
    DeliveryWorker,
    EventRegistry,
    NotificationDeliveryMixin,
    NotificationEvent,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
    NotificationsRouterConfig,
    NotificationTables,
    Notifier,
    QuietHours,
    create_notifications_router,
    next_quiet_start,
    quiet_until,
)
from inator_backend_kit.testing import sqlite_test_engine

T0 = datetime(2026, 11, 22, 9, 0, tzinfo=UTC)
KYIV = ZoneInfo("Europe/Kyiv")


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid7)


class Workspace(Base):
    __tablename__ = "workspaces"
    id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid7)


class Notification(NotificationMixin, Base):
    __tablename__ = "notifications"


class NotificationDelivery(NotificationDeliveryMixin, Base):
    __tablename__ = "notification_deliveries"


class NotificationPreference(NotificationPreferenceMixin, Base):
    __tablename__ = "notification_preferences"


class NotificationSettings(NotificationSettingsMixin, Base):
    __tablename__ = "notification_settings"


EVENTS = EventRegistry(
    [
        NotificationEvent("maintenance.due", "Maintenance due", "An entry is due today"),
        NotificationEvent(
            "maintenance.digest",
            "Daily digest",
            defaults={Channel.INBOX: False, Channel.PUSH: True},
        ),
    ]
)
TABLES = NotificationTables(Notification, NotificationDelivery, NotificationPreference, NotificationSettings)


@dataclass
class Report:
    delivered: int = 0
    failed: int = 0


@dataclass
class FakePush:
    """Answers each send with the next report (default: one device took it)."""

    answers: list[Report] = field(default_factory=list)
    shown: list[dict[str, Any]] = field(default_factory=list)

    async def send(self, user_id: Any, title: str, body: str = "", **options: Any) -> Report:
        self.shown.append({"user": user_id, "title": title, "body": body, **options})
        return self.answers.pop(0) if self.answers else Report(delivered=1)


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    engine = sqlite_test_engine(tmp_path / "notifications.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    yield sessions
    await engine.dispose()


async def a_user(sessions) -> UUID:
    async with sessions() as session, session.begin():
        user = User()
        session.add(user)
        await session.flush()
        return user.id


def notifier(*channels: Channel, **options: Any) -> Notifier:
    return Notifier(EVENTS, TABLES, available=channels or (Channel.INBOX, Channel.PUSH), **options)


async def tell(sessions, n: Notifier, user: UUID, key: str = "due:1", **options: Any) -> UUID | None:
    async with sessions() as session, session.begin():
        return await n.notify(
            session,
            user_id=user,
            event=options.pop("event", "maintenance.due"),
            title=options.pop("title", "Change the filter"),
            dedupe_key=key,
            now=options.pop("now", T0),
            **options,
        )


async def deliveries(sessions) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(sa.select(NotificationDelivery))).scalars())


# -- the inbox ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_event_told_twice_lands_once(db) -> None:
    n = notifier()
    user = await a_user(db)
    assert await tell(db, n, user, "due:1") is not None
    assert await tell(db, n, user, "due:1") is None
    async with db() as session:
        assert await n.unread(session, user) == 1


@pytest.mark.asyncio
async def test_an_event_with_every_channel_off_stores_nothing(db) -> None:
    n = notifier()
    user = await a_user(db)
    async with db() as session, session.begin():
        await n.set_preferences(session, user, {"maintenance.due": {Channel.INBOX: False}})
    assert await tell(db, n, user) is None
    async with db() as session:
        assert (await n.page(session, user)).items == []


@pytest.mark.asyncio
async def test_a_push_only_event_is_stored_read_and_queued_for_the_device(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    async with db() as session:
        assert await n.unread(session, user) == 0
    [row] = await deliveries(db)
    assert (row.channel, row.status) == ("push", "pending")


@pytest.mark.asyncio
async def test_push_is_not_queued_on_a_server_without_it(db) -> None:
    n = notifier(Channel.INBOX)
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    assert await deliveries(db) == []


@pytest.mark.asyncio
async def test_a_link_to_another_site_is_refused(db) -> None:
    n = notifier()
    user = await a_user(db)
    for url in ("https://evil.example/", "//evil.example", "/\t/evil.example"):
        with pytest.raises(ValueError, match="url"):
            await tell(db, n, user, url=url)


@pytest.mark.asyncio
async def test_the_list_pages_newest_first_without_gaps(db) -> None:
    n = notifier()
    user = await a_user(db)
    for minute in range(5):
        await tell(db, n, user, f"due:{minute}", title=f"#{minute}", now=T0 + timedelta(minutes=minute))
    seen: list[str] = []
    cursor = None
    async with db() as session:
        while True:
            page = await n.page(session, user, cursor=cursor, limit=2)
            seen += [row.title for row in page.items]
            if (cursor := page.next_cursor) is None:
                break
    assert seen == ["#4", "#3", "#2", "#1", "#0"]


@pytest.mark.asyncio
async def test_read_all_leaves_what_arrived_after_the_user_looked_unread(db) -> None:
    n = notifier()
    user = await a_user(db)
    seen = await tell(db, n, user, "due:1", now=T0)
    await tell(db, n, user, "due:2", now=T0 + timedelta(minutes=1))
    async with db() as session, session.begin():
        assert await n.read_all(session, user, up_to=seen) == 1
    async with db() as session:
        assert await n.unread(session, user) == 1


@pytest.mark.asyncio
async def test_read_all_up_to_another_accounts_notification_marks_nothing(db) -> None:
    n = notifier()
    user, other = await a_user(db), await a_user(db)
    await tell(db, n, user, "due:1", now=T0)
    theirs = await tell(db, n, other, "due:1", now=T0 + timedelta(minutes=1))
    async with db() as session, session.begin():
        assert await n.read_all(session, user, up_to=theirs) == 0
    async with db() as session:
        assert await n.unread(session, user) == 1
        assert await n.unread(session, other) == 1


@pytest.mark.asyncio
async def test_retention_lets_old_read_rows_go_and_keeps_recent_ones(db) -> None:
    n = notifier()
    user = await a_user(db)
    old = await tell(db, n, user, "due:old", now=T0 - timedelta(days=100))
    await tell(db, n, user, "due:new", now=T0)
    async with db() as session, session.begin():
        await n.mark(session, user, old, read=True)
    async with db() as session, session.begin():
        assert await n.prune(session, now=T0) == 1
    async with db() as session:
        assert [row.dedupe_key for row in (await n.page(session, user)).items] == ["due:new"]


# -- delivery -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_queued_push_reaches_the_device_once(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest", url="/maintenance", tag="maintenance:ws")
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    assert await worker.run_once(T0) == 1
    assert await worker.run_once(T0 + timedelta(minutes=5)) == 0
    [shown] = push.shown
    assert (shown["title"], shown["url"], shown["tag"]) == ("Change the filter", "/maintenance", "maintenance:ws")
    [row] = await deliveries(db)
    assert (row.status, row.available_at) == ("sent", None)


@pytest.mark.asyncio
async def test_a_push_service_that_fails_is_tried_again_later_and_then_given_up(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    push = FakePush(answers=[Report(failed=1)] * 3)
    worker = DeliveryWorker(n, db, push, max_attempts=3, backoff=lambda attempts: 60.0)
    at = T0
    for _ in range(3):
        assert await worker.run_once(at) == 0
        assert await worker.run_once(at + timedelta(seconds=30)) == 0  # not due yet
        at += timedelta(seconds=61)
    assert len(push.shown) == 3
    [row] = await deliveries(db)
    assert (row.status, row.available_at, row.attempt_count) == ("failed", None, 3)


@pytest.mark.asyncio
async def test_a_user_without_devices_is_skipped_not_retried(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    worker = DeliveryWorker(n, db, FakePush(answers=[Report()]))
    assert await worker.run_once(T0) == 1
    [row] = await deliveries(db)
    assert (row.status, row.last_error) == ("skipped", "no devices")


@pytest.mark.asyncio
async def test_a_push_turned_off_after_it_was_queued_is_not_sent(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    async with db() as session, session.begin():
        await n.set_preferences(session, user, {"maintenance.digest": {Channel.PUSH: False}})
    push = FakePush()
    await DeliveryWorker(n, db, push).run_once(T0)
    assert push.shown == []


@pytest.mark.asyncio
async def test_a_push_a_day_late_is_skipped(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest", now=T0)
    push = FakePush()
    await DeliveryWorker(n, db, push).run_once(T0 + timedelta(hours=25))
    assert push.shown == []
    [row] = await deliveries(db)
    assert (row.status, row.last_error) == ("skipped", "stale")


@pytest.mark.asyncio
async def test_quiet_hours_hold_the_push_until_they_end_and_never_the_inbox(db) -> None:
    n = notifier()
    user = await a_user(db)
    async with db() as session, session.begin():
        await n.set_quiet_hours(session, user, QuietHours(time(22, 0), time(7, 0), "Europe/Kyiv"))
    night = datetime(2026, 11, 22, 23, 30, tzinfo=KYIV)
    await tell(db, n, user, "due:1", event="maintenance.due", now=night)
    await tell(db, n, user, "digest:1", event="maintenance.digest", now=night)
    async with db() as session:
        assert await n.unread(session, user) == 1
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    assert await worker.run_once(night + timedelta(hours=1)) == 0
    morning = datetime(2026, 11, 23, 7, 0, tzinfo=KYIV)
    assert await worker.run_once(morning) == 1
    assert len(push.shown) == 1


@pytest.mark.asyncio
async def test_quiet_hours_set_after_queueing_delay_without_spending_attempts(db) -> None:
    n = notifier()
    user = await a_user(db)
    night = datetime(2026, 11, 22, 23, 30, tzinfo=KYIV)
    await tell(db, n, user, "digest:1", event="maintenance.digest", now=night)
    async with db() as session, session.begin():
        await n.set_quiet_hours(session, user, QuietHours(time(22, 0), time(7, 0), "Europe/Kyiv"))
    push = FakePush()
    worker = DeliveryWorker(n, db, push)
    assert await worker.run_once(night) == 0
    [row] = await deliveries(db)
    assert row.attempt_count == 0
    assert await worker.run_once(datetime(2026, 11, 23, 7, 0, tzinfo=KYIV)) == 1


@pytest.mark.parametrize(
    ("clock", "window", "ends"),
    [
        ("23:30", ("22:00", "07:00"), "2026-11-23 07:00"),
        ("03:00", ("22:00", "07:00"), "2026-11-22 07:00"),
        ("07:00", ("22:00", "07:00"), None),
        ("12:00", ("09:00", "13:00"), "2026-11-22 13:00"),
        ("12:00", ("13:00", "09:00"), None),
        ("12:00", ("09:00", "09:00"), None),
    ],
)
def test_quiet_window_ends_on_the_users_clock(clock, window, ends) -> None:
    now = datetime.fromisoformat(f"2026-11-22 {clock}").replace(tzinfo=KYIV)
    start, end = (time.fromisoformat(value) for value in window)
    result = quiet_until(now, KYIV, start, end)
    expected = datetime.fromisoformat(ends).replace(tzinfo=KYIV) if ends else None
    assert result == expected


@pytest.mark.parametrize(
    ("clock", "window", "starts"),
    [
        ("12:00", ("22:00", "07:00"), "2026-11-22 22:00"),
        ("23:30", ("22:00", "07:00"), "2026-11-23 22:00"),
        ("22:00", ("22:00", "07:00"), "2026-11-23 22:00"),
        ("03:00", ("22:00", "07:00"), "2026-11-22 22:00"),
        ("08:00", ("09:00", "13:00"), "2026-11-22 09:00"),
        ("14:00", ("09:00", "13:00"), "2026-11-23 09:00"),
        ("12:00", ("09:00", "09:00"), None),
    ],
)
def test_the_next_quiet_window_starts_on_the_users_clock(clock, window, starts) -> None:
    now = datetime.fromisoformat(f"2026-11-22 {clock}").replace(tzinfo=KYIV)
    start, end = (time.fromisoformat(value) for value in window)
    result = next_quiet_start(now, KYIV, start, end)
    expected = datetime.fromisoformat(starts).replace(tzinfo=KYIV) if starts else None
    assert result == expected
    assert result is None or result.tzinfo is UTC


def test_a_window_starting_in_the_spring_forward_gap_starts_when_deliveries_are_first_held() -> None:
    # Kyiv jumps 03:00 → 04:00 on 2026-03-29 (01:00Z): 03:30 never shows on
    # the clock, and from the jump on the clock is past it.
    start, end = time(3, 30), time(7, 0)
    night_before = datetime(2026, 3, 28, 12, 0, tzinfo=KYIV)
    starts = next_quiet_start(night_before, KYIV, start, end)
    assert starts == datetime(2026, 3, 29, 1, 0, tzinfo=UTC)
    assert quiet_until(starts, KYIV, start, end) is not None
    assert quiet_until(starts - timedelta(seconds=1), KYIV, start, end) is None


# -- the routes ---------------------------------------------------------------


def app_for(sessions, n: Notifier, ntfy: Any = None) -> FastAPI:
    async def current_user(x_user: str = Header()) -> Any:
        try:
            return type("U", (), {"id": UUID(x_user)})()
        except ValueError:
            raise HTTPException(401) from None

    async def get_db():
        async with sessions() as session:
            yield session

    app = FastAPI()
    app.include_router(
        create_notifications_router(
            NotificationsRouterConfig(
                notifier=n, get_db=get_db, get_current_user=current_user, ntfy=ntfy
            )
        )
    )
    return app


def client(app: FastAPI, user: UUID) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-User": str(user)}
    )


@pytest.mark.asyncio
async def test_a_user_reads_their_inbox_and_cannot_touch_anothers(db) -> None:
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    mine = await tell(db, n, me, "due:1", url="/things/1")
    theirs = await tell(db, n, other, "due:1")
    app = app_for(db, n)
    async with client(app, me) as http:
        listed = (await http.get("/notifications")).json()
        assert [item["id"] for item in listed["items"]] == [str(mine)]
        assert (await http.get("/notifications/unread-count")).json() == {"unread": 1}
        assert (await http.post(f"/notifications/{theirs}/read")).status_code == 404
        assert (await http.post(f"/notifications/{mine}/read")).status_code == 204
        assert (await http.get("/notifications/unread-count")).json() == {"unread": 0}
    async with client(app, other) as http:
        assert (await http.get("/notifications/unread-count")).json() == {"unread": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clock", "window", "until", "starts"),
    [
        # Kyiv is UTC+2 in November.
        ("2026-11-22 23:30", ("22:00", "07:00"), "2026-11-23 05:00", "2026-11-23 20:00"),
        ("2026-11-23 03:00", ("22:00", "07:00"), "2026-11-23 05:00", "2026-11-23 20:00"),
        ("2026-11-22 12:00", ("09:00", "13:00"), "2026-11-22 11:00", "2026-11-23 07:00"),
        ("2026-11-22 12:00", ("22:00", "07:00"), None, "2026-11-22 20:00"),
        ("2026-11-22 07:00", ("22:00", "07:00"), None, "2026-11-22 20:00"),
        ("2026-11-22 12:00", (None, None), None, None),
    ],
)
async def test_preferences_say_until_when_quiet_hours_hold_what_is_sent(
    db, clock, window, until, starts
) -> None:
    now = datetime.fromisoformat(clock).replace(tzinfo=KYIV)
    n = notifier(clock=lambda: now)
    me = await a_user(db)
    start, end = window
    quiet = {"from": start, "to": end, "time_zone": "Europe/Kyiv"}
    async with client(app_for(db, n), me) as http:
        saved = (await http.put("/notifications/preferences", json={"quiet_hours": quiet})).json()
        shown = (await http.get("/notifications/preferences")).json()

    def utc(value: str | None) -> datetime | None:
        return datetime.fromisoformat(value).replace(tzinfo=UTC) if value else None

    for body in (saved, shown):
        answered = body["quiet_hours"]
        assert {key: answered[key] for key in ("from", "to", "time_zone")} == {
            "from": f"{start}:00" if start else None,
            "to": f"{end}:00" if end else None,
            "time_zone": "Europe/Kyiv",
        }
        active_until = answered["active_until"]
        next_start = answered["next_start"]
        assert (datetime.fromisoformat(active_until) if active_until else None) == utc(until)
        assert (datetime.fromisoformat(next_start) if next_start else None) == utc(starts)

    # What the page says is when a push told now goes out.
    await tell(db, n, me, "digest:1", event="maintenance.digest", now=now)
    worker = DeliveryWorker(n, db, FakePush())
    goes = utc(until) or now
    assert await worker.run_once(goes - timedelta(seconds=1)) == 0
    assert await worker.run_once(goes) == 1


@pytest.mark.asyncio
async def test_preferences_round_trip_with_defaults_and_quiet_hours(db) -> None:
    noon = datetime(2026, 11, 22, 12, 0, tzinfo=KYIV)
    n = notifier(Channel.INBOX, clock=lambda: noon)
    me = await a_user(db)
    async with client(app_for(db, n), me) as http:
        before = (await http.get("/notifications/preferences")).json()
        assert before["events"][1]["channels"] == {"inbox": False, "push": True, "ntfy": False}
        assert {c["key"]: c["available"] for c in before["channels"]} == {
            "inbox": True,
            "push": False,
            "ntfy": False,
        }
        saved = await http.put(
            "/notifications/preferences",
            json={
                "events": {"maintenance.due": {"push": True}},
                "quiet_hours": {"from": "22:00:00", "to": "07:00:00", "time_zone": "Europe/Kyiv"},
            },
        )
        assert saved.status_code == 200
        body = saved.json()
        assert body["events"][0]["channels"] == {"inbox": True, "push": True, "ntfy": False}
        assert body["quiet_hours"] == {
            "from": "22:00:00",
            "to": "07:00:00",
            "time_zone": "Europe/Kyiv",
            "active_until": None,
            "next_start": "2026-11-22T20:00:00Z",
        }
        refusals = [
            await http.put("/notifications/preferences", json=body)
            for body in (
                {"events": {"nope.event": {"push": True}}},
                {"events": {"maintenance.due": {"pigeon": True}}},
                {"quiet_hours": {"from": "22:00:00", "time_zone": "Europe/Kyiv"}},
                {"quiet_hours": {"from": None, "to": None, "time_zone": "Mars/Base"}},
            )
        ]
        assert [(r.status_code, r.json()["detail"]["code"]) for r in refusals] == [
            (400, "notification.unknown_event"),
            (400, "notification.unknown_channel"),
            (400, "notification.invalid_quiet_hours"),
            (400, "notification.invalid_quiet_hours"),
        ]
        # Nothing of a refused save was kept.
        assert (await http.get("/notifications/preferences")).json() == body


@pytest.mark.asyncio
async def test_leaving_a_workspace_forgets_its_notifications_and_their_deliveries(db) -> None:
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    async with db() as session, session.begin():
        left, kept = Workspace(), Workspace()
        session.add_all([left, kept])
        await session.flush()
        left_id, kept_id = left.id, kept.id
    await tell(db, n, me, "digest:left", event="maintenance.digest", workspace_id=left_id)
    await tell(db, n, me, "due:kept", workspace_id=kept_id)
    await tell(db, n, me, "due:account")
    await tell(db, n, other, "digest:left", event="maintenance.digest", workspace_id=left_id)
    async with db() as session, session.begin():
        assert await n.forget(session, me, left_id) == 1
    async with db() as session:
        mine = (await session.execute(sa.select(Notification.dedupe_key).where(Notification.user_id == me))).scalars()
        assert sorted(mine) == ["due:account", "due:kept"]
        theirs = await session.scalar(sa.select(sa.func.count()).where(Notification.user_id == other))
        assert theirs == 1
    push = FakePush()
    await DeliveryWorker(n, db, push).run_once(T0)
    assert [shown["user"] for shown in push.shown] == [other]



@pytest.mark.asyncio
async def test_a_push_that_raises_on_its_last_attempt_ends_failed(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")

    class Broken:
        async def send(self, *args: Any, **options: Any) -> Report:
            raise RuntimeError("bug")

    await DeliveryWorker(n, db, Broken(), max_attempts=1).run_once(T0)
    [row] = await deliveries(db)
    assert (row.status, row.available_at, row.last_error) == ("failed", None, "unexpected error")
    assert row.finished_at is not None


@pytest.mark.asyncio
async def test_a_worker_that_dies_on_the_last_attempt_leaves_the_row_failed(db) -> None:
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "digest:1", event="maintenance.digest")
    worker = DeliveryWorker(n, db, FakePush(), max_attempts=1)
    async with db() as session, session.begin():
        await worker.queue.claim(session, limit=1, now=T0)  # and never comes back
    assert await worker.run_once(T0 + timedelta(minutes=5)) == 0
    [row] = await deliveries(db)
    assert (row.status, row.available_at) == ("failed", None)
    assert row.finished_at is not None


@pytest.mark.asyncio
async def test_saving_preferences_answers_what_was_saved_and_a_failure_saves_nothing(db) -> None:
    n = notifier()
    me = await a_user(db)
    calls = {"n": 0}
    original = n.preferences

    async def flaky(session, user_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("the answer could not be built")
        return await original(session, user_id)

    n.preferences = flaky  # type: ignore[method-assign]
    async with client(app_for(db, n), me) as http:
        with pytest.raises(RuntimeError):
            await http.put("/notifications/preferences", json={"events": {"maintenance.due": {"push": True}}})
        after = (await http.get("/notifications/preferences")).json()
    assert after["events"][0]["channels"]["push"] is False


@pytest.mark.parametrize(
    ("key", "accepted"),
    [(("user_id", "event", "channel"), True), (("event", "channel", "user_id"), False)],
    ids=["the README's order", "2.1.0's order"],
)
def test_the_head_schema_check_takes_a_migration_keyed_as_the_readme_says(
    key: tuple[str, ...], accepted: bool
) -> None:
    # README: notification_preferences is keyed (user_id, event, channel). A
    # migration is the model's table with its key written out in some order.
    runtime = sa.MetaData()
    User.__table__.to_metadata(runtime)
    NotificationPreference.__table__.to_metadata(runtime)
    migrated = sa.MetaData()
    User.__table__.to_metadata(migrated)
    NotificationPreference.__table__.to_metadata(migrated).append_constraint(
        sa.PrimaryKeyConstraint(*key)
    )
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            migrated.create_all(connection)
            connection.exec_driver_sql(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('head1')")
        with engine.connect() as connection:
            check = MetadataSchemaContract.build(runtime)
            if accepted:
                check(connection, "head1")
            else:
                with pytest.raises(RuntimeError, match="primary key differs"):
                    check(connection, "head1")
    finally:
        engine.dispose()
