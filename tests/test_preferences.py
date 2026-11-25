"""Date and time preferences as an account meets them: what ``/auth/me``
says, what ``PATCH /auth/preferences`` keeps and refuses, and the dates the
server writes for that account (its format, its clock, its zone) — in the
formatter and in the notifications the kit stores and delivers."""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.models import UUIDv7PrimaryKeyMixin
from inator_backend_kit.notifications import (
    Channel,
    EventRegistry,
    NotificationDeliveryMixin,
    NotificationEvent,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
    NotificationTables,
    Notifier,
    QuietHours,
)
from inator_backend_kit.preferences import (
    DateTimeFormatter,
    DateTimePreferences,
    PreferencesRouterConfig,
    UUIDv7UserPreferencesMixin,
    create_preferences_router,
    load_preferences,
    preferences_me_extra,
)
from inator_backend_kit.testing import asgi_client, sqlite_test_engine

ALICE = UUID("01900000-0000-7000-8000-000000000001")
BOB = UUID("01900000-0000-7000-8000-000000000002")
# 2026-10-24 15:05:07 UTC: a Saturday afternoon in London, 18:05 in Kyiv,
# 11:05 in New York.
AFTERNOON = datetime(2026, 10, 24, 15, 5, 7, tzinfo=UTC)
# 23:30 UTC on the 24th is already the 25th in Kyiv (UTC+3 in October).
LATE = datetime(2026, 10, 24, 23, 30, tzinfo=UTC)


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))


class Workspace(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "workspaces"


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


EVENTS = EventRegistry(
    [NotificationEvent("maintenance.due", "Maintenance due", defaults={Channel.INBOX: True, Channel.PUSH: True})]
)
TABLES = NotificationTables(Notification, NotificationDelivery, NotificationPreference, NotificationSettings)


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = sqlite_test_engine(tmp_path / "preferences.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as db:
        db.add_all([User(id=ALICE, username="alice"), User(id=BOB, username="bob")])
        await db.commit()
    yield made
    await engine.dispose()


@pytest_asyncio.fixture
async def app(sessions):
    async def get_db():
        async with sessions() as db:
            yield db

    async def current_user(x_user: str | None = Header(default=None), db=Depends(get_db)):
        user = await db.get(User, UUID(x_user)) if x_user else None
        if user is None:
            raise HTTPException(401, "Not signed in")
        return user

    me_extra = preferences_me_extra(UserPreferences)
    application = FastAPI()
    application.include_router(
        create_preferences_router(PreferencesRouterConfig(
            model=UserPreferences, get_db=get_db, get_current_user=current_user,
        )),
        prefix="/api",
    )

    @application.get("/api/auth/me")
    async def me(user=Depends(current_user), db=Depends(get_db)):
        return {"id": str(user.id), **(await me_extra(user, db))}

    yield application


def client(app, user: UUID | None):
    return asgi_client(app, headers={"X-User": str(user)} if user else None)


def fmt(**choices) -> DateTimeFormatter:
    return DateTimeFormatter(DateTimePreferences(**choices))


# -- the account's preferences ------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_account_has_every_preference_on_auto(app):
    async with client(app, ALICE) as http:
        me = (await http.get("/api/auth/me")).json()
    assert me["preferences"] == {
        "date_format": "auto",
        "clock": "auto",
        "week_start": "auto",
        "time_zone": None,
        "detected_time_zone": None,
        "detected_locale": None,
    }


@pytest.mark.asyncio
async def test_a_change_is_kept_for_that_account_only(app):
    async with client(app, ALICE) as http:
        answer = await http.patch("/api/auth/preferences", json={"date_format": "dotted", "clock": "12h"})
        assert answer.status_code == 200
        assert answer.json()["date_format"] == "dotted"
        assert answer.json()["clock"] == "12h"
        # A second change leaves the first one as it was.
        answer = await http.patch("/api/auth/preferences", json={"week_start": "sun", "time_zone": "Europe/Kyiv"})
        assert answer.status_code == 200
        me = (await http.get("/api/auth/me")).json()["preferences"]
    assert (me["date_format"], me["clock"], me["week_start"], me["time_zone"]) == ("dotted", "12h", "sun", "Europe/Kyiv")
    async with client(app, BOB) as http:
        assert (await http.get("/api/auth/me")).json()["preferences"]["date_format"] == "auto"


@pytest.mark.asyncio
async def test_a_null_time_zone_goes_back_to_the_browsers(app):
    async with client(app, ALICE) as http:
        await http.patch("/api/auth/preferences", json={"time_zone": "Asia/Tokyo"})
        answer = await http.patch("/api/auth/preferences", json={"time_zone": None})
    assert answer.status_code == 200
    assert answer.json()["time_zone"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"date_format": "american"},
        {"clock": "13h"},
        {"week_start": "wed"},
        {"time_zone": "Mars/Olympus_Mons"},
        {"time_zone": "localtime"},
        {"detected_time_zone": "Not/AZone"},
        {"detected_locale": "en US; drop table"},
        {"colour": "red"},
        {"date_format": None},
    ],
)
async def test_a_value_outside_the_choices_is_refused_and_nothing_changes(app, body):
    async with client(app, ALICE) as http:
        answer = await http.patch("/api/auth/preferences", json=body)
        me = (await http.get("/api/auth/me")).json()["preferences"]
    assert answer.status_code == 422
    assert me["date_format"] == "auto" and me["time_zone"] is None


@pytest.mark.asyncio
async def test_the_route_needs_a_signed_in_account(app):
    async with client(app, None) as http:
        assert (await http.patch("/api/auth/preferences", json={"clock": "24h"})).status_code == 401


@pytest.mark.asyncio
async def test_the_browsers_zone_and_locale_are_kept_for_auto(app, sessions):
    async with client(app, ALICE) as http:
        answer = await http.patch(
            "/api/auth/preferences", json={"detected_time_zone": "America/New_York", "detected_locale": "en-US"}
        )
    assert answer.status_code == 200
    async with sessions() as db:
        prefs = await load_preferences(db, UserPreferences, ALICE)
    assert prefs.effective_time_zone == "America/New_York"
    assert DateTimeFormatter(prefs).datetime(AFTERNOON) == "Oct 24, 2026, 11:05 AM"


@pytest.mark.asyncio
async def test_an_account_without_a_row_formats_with_the_defaults(sessions):
    async with sessions() as db:
        prefs = await load_preferences(db, UserPreferences, BOB)
    assert prefs == DateTimePreferences()
    assert prefs.effective_time_zone == "UTC"


# -- the formatter ----------------------------------------------------------------


def test_each_date_format_writes_the_day_its_own_way():
    assert fmt(date_format="named").date(AFTERNOON) == "24 Oct 2026"
    assert fmt(date_format="dotted").date(AFTERNOON) == "24.10.2026"
    assert fmt(date_format="iso").date(AFTERNOON) == "2026-10-24"
    assert fmt(date_format="named").date(AFTERNOON, weekday=True) == "Sat, 24 Oct 2026"


def test_the_clock_choice_writes_the_time_in_24_or_12_hours():
    assert fmt(clock="24h").time(AFTERNOON) == "15:05"
    assert fmt(clock="12h").time(AFTERNOON) == "3:05 PM"
    assert fmt(clock="12h").time(datetime(2026, 10, 24, 0, 7, tzinfo=UTC)) == "12:07 AM"
    assert fmt(clock="12h").time(datetime(2026, 10, 24, 12, 0, tzinfo=UTC)) == "12:00 PM"
    assert fmt(clock="24h").time(datetime(2026, 10, 24, 9, 5, tzinfo=UTC)) == "09:05"
    assert fmt(clock="24h").time(AFTERNOON, seconds=True) == "15:05:07"


def test_date_and_time_together():
    assert fmt(date_format="named", clock="24h").datetime(AFTERNOON) == "24 Oct 2026, 15:05"
    assert fmt(date_format="iso", clock="24h").datetime(AFTERNOON) == "2026-10-24 15:05"
    assert fmt(date_format="dotted", clock="12h").datetime(AFTERNOON) == "24.10.2026, 3:05 PM"


def test_an_instant_is_shown_on_the_chosen_zones_clock_and_day():
    kyiv = fmt(date_format="iso", clock="24h", time_zone="Europe/Kyiv")
    assert kyiv.datetime(LATE) == "2026-10-25 02:30"
    assert kyiv.date(LATE) == "2026-10-25"
    assert fmt(date_format="iso", clock="24h", time_zone="America/New_York").datetime(LATE) == "2026-10-24 19:30"
    assert kyiv.time(LATE, zone_name=True) == "02:30 EEST"


def test_a_chosen_zone_beats_the_browsers_and_auto_follows_the_browser():
    assert fmt(clock="24h", time_zone="Asia/Tokyo", detected_time_zone="Europe/Kyiv").time(AFTERNOON) == "00:05"
    assert fmt(clock="24h", detected_time_zone="Europe/Kyiv").time(AFTERNOON) == "18:05"
    assert fmt(clock="24h").time(AFTERNOON) == "15:05"


def test_a_naive_datetime_is_read_as_utc():
    naive = datetime(2026, 10, 24, 23, 30)
    assert fmt(date_format="iso", clock="24h", time_zone="Europe/Kyiv").datetime(naive) == "2026-10-25 02:30"


def test_a_calendar_day_is_the_same_day_in_every_zone():
    day = date(2026, 10, 24)
    assert fmt(date_format="iso", time_zone="Pacific/Kiritimati").date(day) == "2026-10-24"
    assert fmt(date_format="iso", time_zone="Pacific/Pago_Pago").date(day) == "2026-10-24"


def test_auto_follows_the_browsers_locale():
    assert fmt(detected_locale="en-US").datetime(AFTERNOON) == "Oct 24, 2026, 3:05 PM"
    assert fmt(detected_locale="en-GB").datetime(AFTERNOON) == "24 Oct 2026, 15:05"
    assert fmt(detected_locale="de-DE").datetime(AFTERNOON) == "24.10.2026, 15:05"
    assert fmt(detected_locale="uk").date(AFTERNOON) == "24.10.2026"
    assert fmt(detected_locale="ja-JP").date(AFTERNOON) == "2026-10-24"
    # A chosen format beats the locale; Auto clock keeps the locale's.
    assert fmt(detected_locale="en-US", date_format="iso").datetime(AFTERNOON) == "2026-10-24 3:05 PM"
    assert fmt(detected_locale="en-US", clock="24h").time(AFTERNOON) == "15:05"


def test_auto_without_a_known_locale_is_named_and_24_hours():
    assert fmt().datetime(AFTERNOON) == "24 Oct 2026, 15:05"


def test_the_first_day_of_the_week():
    assert fmt(week_start="mon", detected_locale="en-US").first_weekday == 0
    assert fmt(week_start="sun").first_weekday == 6
    assert fmt(week_start="sat").first_weekday == 5
    # Auto: the browser locale's region.
    assert fmt(detected_locale="en-US").first_weekday == 6
    assert fmt(detected_locale="en-GB").first_weekday == 0
    assert fmt(detected_locale="de-DE").first_weekday == 0
    assert fmt(detected_locale="ar-EG").first_weekday == 5
    assert fmt(detected_locale="fa-IR").first_weekday == 5
    assert fmt().first_weekday == 0
    assert fmt(week_start="sun").week_start(date(2026, 10, 28)) == date(2026, 10, 25)
    assert fmt(week_start="mon").week_start(date(2026, 10, 28)) == date(2026, 10, 26)
    assert fmt(week_start="sat").week_start(date(2026, 10, 28)) == date(2026, 10, 24)


def test_a_missing_value_is_an_em_dash():
    assert fmt().date(None) == "—"
    assert fmt().datetime(None, empty="never") == "never"


def test_a_preference_outside_the_choices_is_refused():
    with pytest.raises(ValueError):
        DateTimePreferences(date_format="american")
    with pytest.raises(ValueError):
        DateTimePreferences(time_zone="Mars/Olympus_Mons")


# -- notifications -------------------------------------------------------------------


async def notify(sessions, n: Notifier, user: UUID, key: str, **options) -> None:
    async with sessions() as db, db.begin():
        await n.notify(db, user_id=user, event="maintenance.due", dedupe_key=key, now=AFTERNOON, **options)


async def stored(sessions, user: UUID) -> list[tuple[str, str]]:
    async with sessions() as db:
        rows = await db.execute(select(Notification.title, Notification.body).where(Notification.user_id == user))
        return [tuple(row) for row in rows]


@pytest.mark.asyncio
async def test_a_notification_writes_its_dates_in_each_recipients_format_and_zone(app, sessions):
    async with client(app, ALICE) as http:
        await http.patch("/api/auth/preferences", json={"date_format": "dotted", "clock": "12h", "time_zone": "Europe/Kyiv"})
    async with client(app, BOB) as http:
        await http.patch("/api/auth/preferences", json={"date_format": "iso", "clock": "24h", "time_zone": "America/New_York"})
    n = Notifier(EVENTS, TABLES, available=(Channel.INBOX, Channel.PUSH), preferences_model=UserPreferences)
    for user in (ALICE, BOB):
        await notify(
            sessions, n, user, "due:1",
            title="Filter due {due:date}",
            body="Booked for {slot:datetime}; reminded at {slot:time}. Keep {{braces}}.",
            dates={"due": date(2026, 10, 31), "slot": LATE},
        )
    assert await stored(sessions, ALICE) == [
        ("Filter due 31.10.2026", "Booked for 25.10.2026, 2:30 AM; reminded at 2:30 AM. Keep {braces}.")
    ]
    assert await stored(sessions, BOB) == [
        ("Filter due 2026-10-31", "Booked for 2026-10-24 19:30; reminded at 19:30. Keep {braces}.")
    ]


@pytest.mark.asyncio
async def test_without_dates_the_text_is_stored_as_written(sessions):
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    await notify(sessions, n, ALICE, "plain", title="Use {braces} as they are")
    assert await stored(sessions, ALICE) == [("Use {braces} as they are", "")]


@pytest.mark.asyncio
async def test_without_a_zone_the_quiet_hours_zone_stands_in(sessions):
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    async with sessions() as db, db.begin():
        await n.set_quiet_hours(db, ALICE, QuietHours(None, None, "Asia/Tokyo"))
    async with sessions() as db:
        formatter = await n.formatter_for(db, ALICE)
    assert formatter.time_zone == "Asia/Tokyo"


@pytest.mark.asyncio
async def test_an_unknown_date_name_is_an_error_not_a_silent_blank(sessions):
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    with pytest.raises(KeyError):
        await notify(sessions, n, ALICE, "bad", title="Due {when:date}", dates={"due": AFTERNOON})


@pytest.mark.asyncio
async def test_the_installations_notifier_writes_dates_in_the_recipients_way(app, sessions):
    from inator_backend_kit.notifications import notifications_for_installation

    async with client(app, ALICE) as http:
        await http.patch("/api/auth/preferences", json={"date_format": "iso", "time_zone": "Europe/Kyiv"})
    installation = notifications_for_installation(
        EVENTS, TABLES, sessions, ntfy=False, preferences_model=UserPreferences
    )
    await notify(sessions, installation.notifier, ALICE, "due:2", title="Due {due:date}", dates={"due": LATE})
    assert await stored(sessions, ALICE) == [("Due 2026-10-25", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Buy {milk}", "Note: }", "{0} {due:date} {{"])
async def test_application_text_goes_in_as_a_value_and_is_never_parsed(app, sessions, name):
    async with client(app, ALICE) as http:
        await http.patch("/api/auth/preferences", json={"date_format": "iso", "time_zone": "Europe/Kyiv"})
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    await notify(
        sessions, n, ALICE, "named",
        title="{item} due {due:date}", body="{item}", texts={"item": name}, dates={"due": LATE},
    )
    assert await stored(sessions, ALICE) == [(f"{name} due 2026-10-25", name)]


@pytest.mark.asyncio
async def test_texts_alone_fill_a_template_without_dates(sessions):
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    await notify(sessions, n, ALICE, "texts", title="Restock {item}", texts={"item": "{oat} milk"})
    assert await stored(sessions, ALICE) == [("Restock {oat} milk", "")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "texts", "dates"),
    [
        ("{item:date}", {"item": "milk"}, None),
        ("{item!r}", {"item": "milk"}, None),
        ("{due:date}", {"due": "milk"}, {"due": LATE}),
        ("{due:{item}}", {"item": "date"}, {"due": LATE}),
        ("{due:{item}}", {"item": "weekday"}, {"due": date(2026, 10, 31)}),
    ],
)
async def test_a_text_takes_no_spec_and_cannot_share_a_dates_name(sessions, title, texts, dates):
    n = Notifier(EVENTS, TABLES, preferences_model=UserPreferences)
    with pytest.raises(ValueError):
        await notify(sessions, n, ALICE, "bad-text", title=title, texts=texts, dates=dates)
    assert await stored(sessions, ALICE) == []


# -- the published contract ------------------------------------------------------------


def test_beside_the_notifications_routes_every_schema_keeps_its_plain_name(app):
    # An application mounts both. Two models of one name make FastAPI publish
    # both under module paths, renaming the notifications' existing
    # PreferencesIn/PreferencesOut in every generated client.
    from inator_backend_kit.notifications import NotificationsRouterConfig, create_notifications_router

    async def no_db():
        yield None

    app.include_router(
        create_notifications_router(
            NotificationsRouterConfig(
                notifier=Notifier(EVENTS, TABLES), get_db=no_db, get_current_user=lambda: None
            )
        ),
        prefix="/api",
    )
    schemas = set(app.openapi()["components"]["schemas"])
    assert {"PreferencesIn", "PreferencesOut", "DateTimePreferencesIn", "DateTimePreferencesOut"} <= schemas
    assert not [name for name in schemas if "__" in name]
