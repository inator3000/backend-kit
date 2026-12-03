"""Daily notices as an account meets them: told once a day at its time on its
Preferences zone's clock, never twice, nothing when its account is disabled
or the application's ``tell`` fails; quiet hours on the same zone.

SQLite, one worker; ``tell`` records what it was asked and stores one
notification per call, as an application's would.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.ids import uuid7
from inator_backend_kit.notifications import (
    DAILY_JOB,
    Channel,
    DailyNotices,
    DailyNoticeSettingsMixin,
    DailyNoticeStateMixin,
    DeliveryWorker,
    EventRegistry,
    NotificationDeliveryMixin,
    NotificationEvent,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
    NotificationTables,
    Notifier,
    notifications_for_installation,
)
from inator_backend_kit.preferences import UUIDv7UserPreferencesMixin, preferred_time_zone
from inator_backend_kit.testing import sqlite_test_engine

DEC = date(2026, 12, 3)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid7)
    disabled_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True), nullable=True)


class Workspace(Base):
    __tablename__ = "workspaces"
    id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True, default=uuid7)
    name: Mapped[str] = mapped_column(sa.String(100))


class Membership(Base):
    __tablename__ = "workspace_memberships"
    workspace_id: Mapped[UUID] = mapped_column(sa.ForeignKey("workspaces.id"), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(sa.ForeignKey("users.id"), primary_key=True)


class UserPreferences(UUIDv7UserPreferencesMixin, Base):
    __tablename__ = "user_preferences"


class Notification(NotificationMixin, Base):
    __tablename__ = "notifications"


class NotificationDelivery(NotificationDeliveryMixin, Base):
    __tablename__ = "notification_deliveries"


class NotificationPreference(NotificationPreferenceMixin, Base):
    __tablename__ = "notification_preferences"


class NotificationSettings(NotificationSettingsMixin, Base):
    __tablename__ = "notification_settings"


class DailySettings(DailyNoticeSettingsMixin, Base):
    # Thinginator's table, with its own switch beside the kit's columns.
    __tablename__ = "maintenance_digest_settings"
    enabled: Mapped[bool] = mapped_column(sa.Boolean, default=False)


class DailyState(DailyNoticeStateMixin, Base):
    __tablename__ = "maintenance_notice_state"


EVENTS = EventRegistry(
    [
        NotificationEvent("dates.birthday", "Birthdays"),
        NotificationEvent(
            "dates.digest", "Daily digest", defaults={Channel.INBOX: False, Channel.PUSH: True}
        ),
    ]
)
TABLES = NotificationTables(Notification, NotificationDelivery, NotificationPreference, NotificationSettings)


@dataclass
class Teller:
    """The application's ``tell``: records each call and stores a digest."""

    calls: list[dict[str, Any]] = field(default_factory=list)
    fail: bool = False

    async def __call__(self, db, notifier, *, user_id, workspace_id, name, day, today, instant) -> bool:
        self.calls.append({"user": user_id, "workspace": workspace_id, "name": name, "day": day, "today": today})
        told = await notifier.notify(
            db,
            user_id=user_id,
            event="dates.digest",
            title="Close family · {archive}",
            texts={"archive": name},
            dedupe_key=f"digest:{workspace_id}:{day}",
            workspace_id=workspace_id,
            now=instant,
        )
        if self.fail:
            raise RuntimeError("the application's tell failed")
        return told is not None


@pytest_asyncio.fixture
async def db(tmp_path: Path):
    engine = sqlite_test_engine(tmp_path / "daily.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def daily(teller: Teller, **options: Any) -> DailyNotices:
    return DailyNotices(
        teller,
        settings=DailySettings,
        state=DailyState,
        users=User,
        workspaces=Workspace,
        memberships=Membership,
        **options,
    )


def notifier(d: DailyNotices | None, *, preferences: bool = True, clock: datetime | None = None) -> Notifier:
    return Notifier(
        EVENTS,
        TABLES,
        available=(Channel.INBOX, Channel.PUSH),
        preferences_model=UserPreferences if preferences else None,
        daily=d,
        **({"clock": lambda: clock} if clock else {}),
    )


async def an_account(
    sessions,
    *,
    send_at: time | None = None,
    zone: str | None = None,
    detected: str | None = None,
    workspaces: tuple[str, ...] = ("Home",),
    disabled: bool = False,
) -> UUID:
    async with sessions() as session, session.begin():
        user = User(disabled_at=datetime(2026, 1, 1, tzinfo=UTC) if disabled else None)
        session.add(user)
        await session.flush()
        if send_at is not None:
            session.add(DailySettings(user_id=user.id, send_at=send_at))
        if zone is not None or detected is not None:
            session.add(UserPreferences(user_id=user.id, time_zone=zone, detected_time_zone=detected))
        for name in workspaces:
            workspace = Workspace(name=name)
            session.add(workspace)
            await session.flush()
            session.add(Membership(workspace_id=workspace.id, user_id=user.id))
        return user.id


async def look(sessions, d: DailyNotices, at: datetime, **options: Any) -> int:
    return await d.run(notifier(d, **options), sessions, now=at)


async def stored(sessions) -> int:
    async with sessions() as session:
        return await session.scalar(sa.select(sa.func.count()).select_from(Notification))


def utc(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


# -- the time on the account's clock -------------------------------------------------


@pytest.mark.asyncio
async def test_the_day_is_told_once_its_time_comes_on_the_accounts_zone(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, send_at=time(8, 30), zone="America/New_York")

    # 08:25 in New York (UTC-5): not yet, though UTC has long passed 08:30.
    assert await look(db, d, utc(2026, 12, 3, 13, 25)) == 0
    assert teller.calls == []
    assert await look(db, d, utc(2026, 12, 3, 13, 30)) == 1
    assert [(c["day"], c["today"], c["name"]) for c in teller.calls] == [(DEC, DEC, "Home")]
    # Later looks the same day tell nothing more.
    assert await look(db, d, utc(2026, 12, 3, 18, 0)) == 0
    assert len(teller.calls) == 1
    # The next day is told at its own time.
    assert await look(db, d, utc(2026, 12, 4, 13, 31)) == 1
    assert teller.calls[-1]["day"] == date(2026, 12, 4)


@pytest.mark.asyncio
async def test_an_account_that_never_picked_a_time_is_told_at_nine(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, zone="Europe/Kyiv")

    assert await look(db, d, utc(2026, 12, 3, 6, 55)) == 0  # 08:55 in Kyiv
    assert await look(db, d, utc(2026, 12, 3, 7, 0)) == 1


@pytest.mark.asyncio
async def test_on_the_day_the_clocks_go_forward_the_time_is_kept_on_the_new_offset(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, send_at=time(9, 0), zone="Europe/Kyiv")
    await an_account(db, send_at=time(3, 30), zone="Europe/Kyiv", workspaces=("Gap",))

    # 2026-03-29: Kyiv goes from 03:00 (UTC+2) to 04:00 (UTC+3).
    assert await look(db, d, utc(2026, 3, 29, 0, 55)) == 0  # 02:55, before the jump
    # 03:30 never happens that day: the first look after the jump tells it.
    assert await look(db, d, utc(2026, 3, 29, 1, 0)) == 1  # 04:00
    assert teller.calls[-1]["name"] == "Gap"
    assert await look(db, d, utc(2026, 3, 29, 5, 55)) == 0  # 08:55 on UTC+3
    assert await look(db, d, utc(2026, 3, 29, 6, 0)) == 1  # 09:00 on UTC+3
    assert teller.calls[-1]["day"] == date(2026, 3, 29)


@pytest.mark.asyncio
async def test_on_the_day_the_clocks_go_back_a_time_read_twice_tells_once(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, send_at=time(3, 30), zone="Europe/Kyiv")

    # 2026-10-25: Kyiv reads 03:00-04:00 twice (UTC+3, then UTC+2).
    assert await look(db, d, utc(2026, 10, 25, 0, 30)) == 1  # 03:30 on UTC+3
    assert await look(db, d, utc(2026, 10, 25, 1, 30)) == 0  # 03:30 again, on UTC+2
    assert len(teller.calls) == 1


@pytest.mark.asyncio
async def test_a_time_just_before_midnight_is_told_by_the_looks_just_after_it_and_no_later(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, send_at=time(23, 55), zone="Europe/Kyiv")  # 21:55 UTC in December

    # 00:04 the next day, 9 minutes after the time: still that day.
    assert await look(db, d, utc(2026, 12, 3, 22, 4)) == 1
    assert teller.calls == [
        {**teller.calls[0], "day": DEC, "today": date(2026, 12, 4)},
    ]

    late = Teller()
    d = daily(late)
    await an_account(db, send_at=time(23, 55), zone="Europe/Kyiv", workspaces=("Late",))
    # 11 minutes after the time: two looks' worth have gone by; the day is not caught up.
    assert await look(db, d, utc(2026, 12, 3, 22, 6)) == 0
    assert [c for c in late.calls if c["name"] == "Late"] == []


# -- once, or not at all ---------------------------------------------------------


@pytest.mark.asyncio
async def test_two_looks_of_one_day_tell_each_workspace_once(db) -> None:
    teller = Teller()
    d = daily(teller)
    user = await an_account(db, zone="Europe/Kyiv", workspaces=("Home", "Office"))
    at = utc(2026, 12, 3, 7, 5)

    assert await look(db, d, at) == 2
    assert await look(db, d, at) == 0  # a restart, or a second replica, an instant later
    assert sorted(c["name"] for c in teller.calls) == ["Home", "Office"]
    async with db() as session:
        claims = (await session.execute(sa.select(DailyState.last_sent_on).where(DailyState.user_id == user))).scalars()
        assert list(claims) == [DEC, DEC]


@pytest.mark.asyncio
async def test_a_tell_that_fails_stores_neither_its_notices_nor_the_claim(db) -> None:
    teller = Teller(fail=True)
    d = daily(teller)
    await an_account(db, zone="Europe/Kyiv")
    at = utc(2026, 12, 3, 7, 5)

    assert await look(db, d, at) == 0
    assert await stored(db) == 0
    async with db() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(DailyState)) == 0
    # The next look tries the day again.
    teller.fail = False
    assert await look(db, d, at + timedelta(minutes=5)) == 1
    assert await stored(db) == 1


@pytest.mark.asyncio
async def test_one_workspace_that_fails_does_not_keep_the_others_from_being_told(db) -> None:
    class FailsForOne(Teller):
        async def __call__(self, db, notifier, **kw: Any) -> bool:
            self.fail = kw["name"] == "Broken"
            return await super().__call__(db, notifier, **kw)

    teller = FailsForOne()
    d = daily(teller)
    await an_account(db, zone="Europe/Kyiv", workspaces=("Broken", "Home"))
    assert await look(db, d, utc(2026, 12, 3, 7, 5)) == 1
    assert await stored(db) == 1


@pytest.mark.asyncio
async def test_a_disabled_account_is_told_nothing(db) -> None:
    teller = Teller()
    d = daily(teller)
    await an_account(db, zone="Europe/Kyiv", disabled=True)

    assert await look(db, d, utc(2026, 12, 3, 7, 5)) == 0
    assert teller.calls == []


@pytest.mark.asyncio
async def test_a_workspace_the_prefilter_passes_over_is_not_claimed(db) -> None:
    teller = Teller()
    asked: list[tuple[UUID, date]] = []
    has_news = {"Home": False}

    async def prefilter(session, *, workspace_id: UUID, today: date) -> bool:
        asked.append((workspace_id, today))
        name = await session.scalar(sa.select(Workspace.name).where(Workspace.id == workspace_id))
        return has_news[name]

    d = daily(teller, prefilter=prefilter)
    await an_account(db, zone="Europe/Kyiv")
    assert await look(db, d, utc(2026, 12, 3, 7, 5)) == 0
    assert teller.calls == [] and [day for _, day in asked] == [DEC]
    # Something turns up later that day: the day was never claimed, so it is told.
    has_news["Home"] = True
    assert await look(db, d, utc(2026, 12, 3, 9, 0)) == 1


# -- the zone -----------------------------------------------------------------------


def test_the_zone_is_the_chosen_one_else_the_browsers_else_the_applications() -> None:
    assert preferred_time_zone("Asia/Tokyo", "America/New_York", "Europe/Kyiv") == "Asia/Tokyo"
    assert preferred_time_zone(None, "America/New_York", "Europe/Kyiv") == "America/New_York"
    assert preferred_time_zone(None, None, "Europe/Kyiv") == "Europe/Kyiv"
    # A name this server cannot read is passed over.
    assert preferred_time_zone("Mars/Olympus", "America/New_York", "Europe/Kyiv") == "America/New_York"
    assert preferred_time_zone("Mars/Olympus", "localtime", "Europe/Kyiv") == "Europe/Kyiv"


@pytest.mark.asyncio
async def test_without_a_zone_of_its_own_the_account_is_on_its_browsers_then_the_applications(db) -> None:
    teller = Teller()
    d = daily(teller, default_time_zone="Asia/Tokyo")
    await an_account(db, detected="America/New_York", workspaces=("Browser",))
    await an_account(db, workspaces=("Default",))

    # 09:05 in Tokyo (UTC+9) is 19:05 the day before in New York.
    assert await look(db, d, utc(2026, 12, 3, 0, 5)) == 2
    assert {c["name"]: c["day"] for c in teller.calls} == {"Default": DEC, "Browser": date(2026, 12, 2)}
    assert await look(db, d, utc(2026, 12, 3, 13, 55)) == 0  # 08:55 in New York
    assert await look(db, d, utc(2026, 12, 3, 14, 5)) == 1  # 09:05 in New York
    assert (teller.calls[-1]["name"], teller.calls[-1]["day"]) == ("Browser", DEC)


@pytest.mark.asyncio
async def test_without_preferences_the_account_is_on_the_zone_saved_with_its_quiet_hours(db) -> None:
    teller = Teller()
    d = daily(teller)
    user = await an_account(db)
    async with db() as session, session.begin():
        session.add(
            NotificationSettings(user_id=user, quiet_from=time(22, 0), quiet_to=time(7, 0), time_zone="Asia/Tokyo")
        )

    assert await look(db, d, utc(2026, 12, 2, 23, 55)) == 0  # 08:55 in Tokyo
    assert await look(db, d, utc(2026, 12, 3, 0, 5)) == 1  # 09:05 in Tokyo, 02:05 in Kyiv
    async with client(app_for(db, notifier(d)), user) as http:
        assert (await http.get("/notifications/preferences")).json()["daily"]["time_zone"] == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_a_settings_row_without_quiet_hours_leaves_the_account_on_the_applications_zone(db) -> None:
    # Saving an ntfy topic alone makes a settings row holding the column's default zone.
    teller = Teller()
    d = daily(teller, default_time_zone="Asia/Tokyo")
    user = await an_account(db)
    async with db() as session, session.begin():
        session.add(NotificationSettings(user_id=user, ntfy_url="https://ntfy.sh/mine"))

    assert await look(db, d, utc(2026, 12, 3, 0, 5)) == 1  # 09:05 in Tokyo, 02:05 in Kyiv
    async with client(app_for(db, notifier(d)), user) as http:
        assert (await http.get("/notifications/preferences")).json()["daily"]["time_zone"] == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_a_workspace_told_today_is_not_looked_at_again_until_tomorrow(db) -> None:
    teller = Teller()
    asked: list[date] = []

    async def prefilter(session, *, workspace_id: UUID, today: date) -> bool:
        asked.append(today)
        return True

    d = daily(teller, prefilter=prefilter)
    await an_account(db, zone="Europe/Kyiv")
    assert await look(db, d, utc(2026, 12, 3, 7, 5)) == 1
    await look(db, d, utc(2026, 12, 3, 7, 10))
    await look(db, d, utc(2026, 12, 3, 20, 0))
    assert asked == [DEC]
    assert await look(db, d, utc(2026, 12, 4, 7, 5)) == 1
    assert asked == [DEC, date(2026, 12, 4)]


# -- quiet hours on the Preferences zone ------------------------------------------------


async def quiet_account(sessions, *, zone: str | None) -> UUID:
    user = await an_account(sessions, zone=zone, workspaces=())
    async with sessions() as session, session.begin():
        session.add(NotificationSettings(user_id=user, quiet_from=time(22, 0), quiet_to=time(7, 0), time_zone="UTC"))
    return user


async def push_queued_until(sessions, n: Notifier, user: UUID, at: datetime) -> datetime:
    async with sessions() as session, session.begin():
        await n.notify(session, user_id=user, event="dates.digest", title="Digest", dedupe_key=str(at), now=at)
    async with sessions() as session:
        row = (await session.execute(sa.select(NotificationDelivery.available_at))).scalars().one()
    return row if row.tzinfo else row.replace(tzinfo=UTC)


@pytest.mark.asyncio
async def test_quiet_hours_hold_pushes_on_the_preferences_zone(db) -> None:
    user = await quiet_account(db, zone="Asia/Tokyo")
    at = utc(2026, 12, 3, 14, 0)  # 23:00 in Tokyo, 14:00 in the zone saved with the window
    until = await push_queued_until(db, notifier(None), user, at)
    assert until == utc(2026, 12, 3, 22, 0)  # 07:00 in Tokyo


@pytest.mark.asyncio
async def test_without_preferences_quiet_hours_stay_on_the_zone_saved_with_them(db) -> None:
    user = await quiet_account(db, zone="Asia/Tokyo")
    at = utc(2026, 12, 3, 14, 0)
    until = await push_queued_until(db, notifier(None, preferences=False), user, at)
    assert until == at


@pytest.mark.asyncio
async def test_the_worker_holds_a_queued_push_by_the_preferences_zone(db) -> None:
    n = notifier(None)
    user = await an_account(db, zone="Asia/Tokyo", workspaces=())
    at = utc(2026, 12, 3, 14, 0)  # 23:00 in Tokyo
    assert await push_queued_until(db, n, user, at) == at
    # Quiet hours set after it was queued, from a browser on UTC.
    async with db() as session, session.begin():
        session.add(NotificationSettings(user_id=user, quiet_from=time(22, 0), quiet_to=time(7, 0), time_zone="UTC"))

    class Push:
        shown: list[str] = []

        async def send(self, user_id: Any, title: str, body: str = "", **options: Any) -> Any:
            self.shown.append(title)
            return type("Report", (), {"delivered": 1, "failed": 0})()

    push = Push()
    await DeliveryWorker(n, db, push).run_once(now=at)
    assert push.shown == []


# -- Settings → Notifications ----------------------------------------------------


def app_for(sessions, n: Notifier) -> FastAPI:
    async def current_user(x_user: str = Header()) -> Any:
        try:
            return type("U", (), {"id": UUID(x_user)})()
        except ValueError:
            raise HTTPException(401) from None

    async def get_db():
        async with sessions() as session:
            yield session

    from inator_backend_kit.notifications import NotificationsRouterConfig, create_notifications_router

    app = FastAPI()
    app.include_router(
        create_notifications_router(NotificationsRouterConfig(notifier=n, get_db=get_db, get_current_user=current_user))
    )
    return app


def client(app: FastAPI, user: UUID) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"X-User": str(user)}
    )


@pytest.mark.asyncio
async def test_the_account_reads_and_sets_its_time_and_sees_the_zone_it_is_on(db) -> None:
    d = daily(Teller())
    user = await an_account(db, zone="Asia/Tokyo")
    other = await an_account(db)
    async with client(app_for(db, notifier(d)), user) as http:
        got = (await http.get("/notifications/preferences")).json()
        assert got["daily"] == {"send_at": "09:00:00", "time_zone": "Asia/Tokyo"}
        # The quiet hours line names the zone they are held by, not the one saved with them.
        assert got["quiet_hours"]["time_zone"] == "Asia/Tokyo"

        saved = await http.put(
            "/notifications/preferences",
            json={"daily": {"send_at": "07:15:42"}, "quiet_hours": {"from": None, "to": None, "time_zone": "UTC"}},
        )
        assert saved.status_code == 200
        assert saved.json()["daily"]["send_at"] == "07:15:00"
        assert saved.json()["quiet_hours"]["time_zone"] == "Asia/Tokyo"
        assert (await http.get("/notifications/preferences")).json()["daily"]["send_at"] == "07:15:00"
        # A PUT without it keeps it.
        await http.put("/notifications/preferences", json={"events": {}})
        assert (await http.get("/notifications/preferences")).json()["daily"]["send_at"] == "07:15:00"
    async with client(app_for(db, notifier(d)), other) as http:
        assert (await http.get("/notifications/preferences")).json()["daily"]["send_at"] == "09:00:00"


@pytest.mark.asyncio
async def test_a_saved_time_is_the_one_the_look_uses(db) -> None:
    teller = Teller()
    d = daily(teller)
    user = await an_account(db, zone="Europe/Kyiv")
    async with client(app_for(db, notifier(d)), user) as http:
        await http.put("/notifications/preferences", json={"daily": {"send_at": "06:30"}})
    assert await look(db, d, utc(2026, 12, 3, 4, 35)) == 1  # 06:35 in Kyiv


@pytest.mark.asyncio
async def test_an_application_without_daily_notices_reports_none_and_refuses_a_time(db) -> None:
    user = await an_account(db)
    async with client(app_for(db, notifier(None)), user) as http:
        assert (await http.get("/notifications/preferences")).json()["daily"] is None
        refused = await http.put("/notifications/preferences", json={"daily": {"send_at": "07:00"}})
        assert refused.status_code == 400
        assert refused.json()["detail"]["code"] == "notification.daily_unavailable"


def test_the_installation_runs_the_look_with_its_other_jobs_only_when_it_has_daily_notices() -> None:
    def sessions() -> Any:
        raise AssertionError("not called")

    plain = notifications_for_installation(EVENTS, TABLES, sessions, ntfy=False)
    assert DAILY_JOB not in plain.periodic_jobs()
    wired = notifications_for_installation(
        EVENTS, TABLES, sessions, ntfy=False, preferences_model=UserPreferences, daily=daily(Teller())
    )
    assert DAILY_JOB in wired.periodic_jobs()


@pytest.mark.asyncio
async def test_the_installations_look_tells_through_its_notifier(db) -> None:
    teller = Teller()
    wired = notifications_for_installation(
        EVENTS, TABLES, db, ntfy=False, preferences_model=UserPreferences, daily=daily(teller)
    )
    wired.notifier.clock = lambda: utc(2026, 12, 3, 7, 5)
    await an_account(db, zone="Europe/Kyiv")
    # Inbox only here: the digest (push by default) is told to no channel.
    assert await wired.daily_look() == 0
    assert [c["day"] for c in teller.calls] == [DEC]

