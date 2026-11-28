"""The viewer's zone for one request: ``X-Timezone`` (the UI kit sends it on
every API call) against the account's date and time preferences.

Order: the zone the account chose in Settings → the browser's zone the header
names → the browser's zone the account last reported (``detected_time_zone``)
→ UTC. A header that is no IANA zone counts as none; it never fails a request.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from sqlalchemy import String
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.requests import HTTPConnection

from inator_backend_kit.models import UUIDv7PrimaryKeyMixin
from inator_backend_kit.preferences import (
    TIME_ZONE_HEADER,
    DateTimePreferences,
    PreferencesRouterConfig,
    PreferencesService,
    UUIDv7UserPreferencesMixin,
    create_request_time_zone_dependency,
    header_time_zone,
    request_time_zone,
    request_today,
    today_in,
)
from inator_backend_kit.testing import asgi_client, sqlite_test_engine

ALICE = UUID("01900000-0000-7000-8000-000000000001")
# 21:30 UTC on 20 October is already the 21st in Kyiv (UTC+3) and still the
# 20th in New York (UTC-4).
LATE = datetime(2026, 10, 20, 21, 30, tzinfo=UTC)


def connection(zone: str | None = None, *, raw: list[tuple[bytes, bytes]] | None = None) -> HTTPConnection:
    headers = raw if raw is not None else ([(b"x-timezone", zone.encode())] if zone is not None else [])
    return HTTPConnection({"type": "http", "method": "GET", "path": "/", "headers": headers})


def test_the_header_names_the_zone():
    assert TIME_ZONE_HEADER == "X-Timezone"
    assert request_time_zone(connection("Europe/Kyiv")) == "Europe/Kyiv"
    assert request_time_zone(connection("America/New_York"), DateTimePreferences()) == "America/New_York"


def test_an_old_name_reads_as_the_current_one():
    assert header_time_zone(connection("Europe/Kiev")) == "Europe/Kyiv"


@pytest.mark.parametrize(
    "value",
    [
        "",
        " Europe/Kyiv",
        "Mars/Olympus_Mons",
        "+02:00",
        "localtime",
        "posix/Europe/Kyiv",
        "../../etc/passwd",
        "/etc/localtime",
        "Europe/" + "K" * 300,
        "Європа/Київ",
    ],
)
def test_a_header_that_is_no_zone_counts_as_none(value):
    assert header_time_zone(connection(raw=[(b"x-timezone", value.encode())])) is None
    assert request_time_zone(connection(raw=[(b"x-timezone", value.encode())])) == "UTC"
    assert (
        request_time_zone(
            connection(raw=[(b"x-timezone", value.encode())]),
            DateTimePreferences(detected_time_zone="Asia/Tokyo"),
        )
        == "Asia/Tokyo"
    )


def test_the_zone_the_account_chose_wins_over_the_browser():
    chosen = DateTimePreferences(time_zone="Asia/Tokyo", detected_time_zone="Europe/Kyiv")
    assert request_time_zone(connection("America/New_York"), chosen) == "Asia/Tokyo"


def test_the_header_replaces_only_auto():
    auto = DateTimePreferences(detected_time_zone="Europe/London")
    assert request_time_zone(connection("Europe/Kyiv"), auto) == "Europe/Kyiv"


def test_without_a_header_the_reported_zone_then_utc():
    assert request_time_zone(connection(), DateTimePreferences(detected_time_zone="Europe/Kyiv")) == "Europe/Kyiv"
    assert request_time_zone(connection(), DateTimePreferences()) == "UTC"
    assert request_time_zone(connection()) == "UTC"


def test_today_is_the_viewers_date():
    assert request_today(connection("Europe/Kyiv"), now=LATE) == date(2026, 10, 21)
    assert request_today(connection("America/New_York"), now=LATE) == date(2026, 10, 20)
    assert request_today(connection(), now=LATE) == date(2026, 10, 20)
    assert request_today(connection("nope"), now=LATE) == date(2026, 10, 20)
    chosen = DateTimePreferences(time_zone="America/New_York")
    assert request_today(connection("Europe/Kyiv"), chosen, now=LATE) == date(2026, 10, 20)


def test_today_in_a_zone_a_dependency_answered():
    assert today_in("Europe/Kyiv", now=LATE) == date(2026, 10, 21)
    assert today_in("UTC", now=LATE) == date(2026, 10, 20)


def test_today_needs_an_aware_instant():
    with pytest.raises(ValueError):
        request_today(connection("Europe/Kyiv"), now=datetime(2026, 10, 20, 21, 30))
    with pytest.raises(ValueError):
        today_in("Europe/Kyiv", now=datetime(2026, 10, 20, 21, 30))


# -- the dependency: the signed-in account's preferences, loaded once ------------


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))


class UserPreferences(UUIDv7UserPreferencesMixin, Base):
    __tablename__ = "user_preferences"


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = sqlite_test_engine(tmp_path / "zone.db")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as db:
        db.add(User(id=ALICE, username="alice"))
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

    viewer_zone = create_request_time_zone_dependency(
        PreferencesRouterConfig(model=UserPreferences, get_db=get_db, get_current_user=current_user)
    )
    application = FastAPI()

    @application.get("/api/zone")
    async def zone(name: str = Depends(viewer_zone)):
        return {"zone": name}

    @application.get("/api/today")
    async def today(name: str = Depends(viewer_zone)):
        return {"today": today_in(name, now=LATE).isoformat()}

    @application.get("/api/public-zone")
    async def public_zone(request: Request):
        return {"zone": request_time_zone(request)}

    yield application


async def ask(app, path: str, zone: str | None, *, user: UUID | None = ALICE) -> tuple[int, dict]:
    headers = {}
    if user is not None:
        headers["X-User"] = str(user)
    if zone is not None:
        headers[TIME_ZONE_HEADER] = zone
    async with asgi_client(app, headers=headers) as client:
        response = await client.get(path)
    return response.status_code, response.json()


@pytest.mark.asyncio
async def test_the_dependency_honours_the_header_while_the_zone_is_auto(app):
    assert await ask(app, "/api/zone", "Europe/Kyiv") == (200, {"zone": "Europe/Kyiv"})
    assert await ask(app, "/api/zone", None) == (200, {"zone": "UTC"})
    assert await ask(app, "/api/today", "Europe/Kyiv") == (200, {"today": "2026-10-21"})
    assert await ask(app, "/api/today", "America/New_York") == (200, {"today": "2026-10-20"})


@pytest.mark.asyncio
async def test_the_dependency_ignores_a_header_that_is_no_zone(app):
    assert await ask(app, "/api/zone", "Not/A_Zone") == (200, {"zone": "UTC"})
    assert await ask(app, "/api/zone", "x" * 4000) == (200, {"zone": "UTC"})


@pytest.mark.asyncio
async def test_the_dependency_puts_the_chosen_zone_first(app, sessions):
    async with sessions() as db:
        await PreferencesService(db, UserPreferences).change(ALICE, {"detected_time_zone": "Europe/London"})
    assert await ask(app, "/api/zone", None) == (200, {"zone": "Europe/London"})
    assert await ask(app, "/api/zone", "Europe/Kyiv") == (200, {"zone": "Europe/Kyiv"})
    async with sessions() as db:
        await PreferencesService(db, UserPreferences).change(ALICE, {"time_zone": "Asia/Tokyo"})
    assert await ask(app, "/api/zone", "Europe/Kyiv") == (200, {"zone": "Asia/Tokyo"})


@pytest.mark.asyncio
async def test_the_dependency_needs_a_signed_in_account_but_the_function_does_not(app):
    assert (await ask(app, "/api/zone", "Europe/Kyiv", user=None))[0] == 401
    assert await ask(app, "/api/public-zone", "Europe/Kyiv", user=None) == (200, {"zone": "Europe/Kyiv"})
    assert await ask(app, "/api/public-zone", "nope", user=None) == (200, {"zone": "UTC"})
