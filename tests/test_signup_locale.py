"""A new account's dates are in its browser's way from the start.

Auto resolves from the locale the browser reports on its first signed-in
load. A notice written before that report (a digest run between sign-up and
the first page load, an account made by SSO or an API client) used to get
the fallback "2 Dec 2026" for good, because its text is written once. The
sign-up now names the locale (the body's ``locale``, else
``Accept-Language``), and the account starts with it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from uuid import UUID

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.orm import DeclarativeBase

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
)

from inator_backend_kit.preferences import SQLPreferences

from _oidc_deploy import (
    BOOTSTRAP_CODE,
    PASSWORD,
    SsoApp,
    UserPreferences,
    bearer,
    deploy,
    first_admin,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio


class Base(DeclarativeBase):
    """The notifications, in a metadata of their own: the SSO application's
    tables are shared with other modules. ``users`` stands for the
    application's table, which exists already."""


class Users(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"


class Workspace(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "workspaces"


class Notification(NotificationMixin, Base):
    __tablename__ = "notifications"


class NotificationDelivery(NotificationDeliveryMixin, Base):
    __tablename__ = "notification_deliveries"


class NotificationPreference(NotificationPreferenceMixin, Base):
    __tablename__ = "notification_preferences"


class NotificationSettings(NotificationSettingsMixin, Base):
    __tablename__ = "notification_settings"


EVENTS = EventRegistry([NotificationEvent("thing.overdue", "Overdue", defaults={Channel.INBOX: True})])
TABLES = NotificationTables(Notification, NotificationDelivery, NotificationPreference, NotificationSettings)
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
US = "Overdue since Dec 2, 2026"
FALLBACK = "Overdue since 2 Dec 2026"


def browser(sso: SsoApp, accept_language: str | None, address: str = "203.0.113.10") -> AsyncClient:
    http = sso.client(address)
    if accept_language is not None:
        http.headers["Accept-Language"] = accept_language
    return http


async def account_id(http: AsyncClient, headers: dict[str, str]) -> UUID:
    me = await http.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    return UUID(me.json()["id"])


async def notice_body(
    sso: SsoApp, user_id: UUID, body: str = "Overdue since {due:date}", due: date | datetime = date(2026, 12, 2)
) -> str:
    """What a notice written now, before any browser report, says."""

    async with sso.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    notifier = Notifier(EVENTS, TABLES, available=(Channel.INBOX,), preferences_model=UserPreferences)
    async with sso.sessions() as db, db.begin():
        await notifier.notify(
            db, user_id=user_id, event="thing.overdue", dedupe_key=f"overdue:{user_id}", now=NOW,
            title="Filter", body=body, dates={"due": due},
        )
    async with sso.sessions() as db:
        return (
            await db.execute(select(Notification.body).where(Notification.user_id == user_id))
        ).scalar_one()


async def sign_up(
    sso: SsoApp, accept_language: str | None = None, time_zone: str | None = None, **body
) -> tuple[UUID, dict[str, str]]:
    """The first account (BOOTSTRAP_CODE), from a browser sending ``accept_language``
    and, as the UI kit's API client does, its zone in ``X-Timezone``."""

    async with browser(sso, accept_language) as http:
        if time_zone is not None:
            http.headers["X-Timezone"] = time_zone
        response = await http.post(
            "/api/auth/register",
            json={"username": "jordan", "password": PASSWORD, "invite_code": BOOTSTRAP_CODE, **body},
        )
        assert response.status_code == 200, response.text
        headers = bearer(response)
        return await account_id(http, headers), headers


async def test_an_account_signed_up_in_a_us_browser_gets_us_dates_before_its_browser_reports(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    user, _ = await sign_up(sso, "en-US,en;q=0.9")
    assert await notice_body(sso, user) == US


async def test_a_us_sign_up_in_new_york_gets_the_day_and_hour_of_new_york(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    user, _ = await sign_up(sso, "en-US", "America/New_York")
    # 03:30 UTC on the 3rd is 22:30 on the 2nd in New York.
    due = datetime(2026, 12, 3, 3, 30, tzinfo=UTC)
    assert await notice_body(sso, user, "Due {due:datetime}", due) == "Due Dec 2, 2026, 10:30 PM"


async def test_an_invited_account_starts_with_its_browsers_locale(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    async with browser(sso, None) as http:
        admin = await first_admin(http)
        code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
    async with browser(sso, "en-US", "203.0.113.77") as http:
        response = await http.post(
            "/api/auth/register", json={"username": "sam", "password": PASSWORD, "invite_code": code}
        )
        assert response.status_code == 200, response.text
        user = await account_id(http, bearer(response))
    assert await notice_body(sso, user) == US


async def test_an_account_made_by_its_first_sso_sign_in_starts_with_its_browsers_locale(tmp_path):
    sso = await deploy(tmp_path, preferences=True, registration=True)
    async with browser(sso, None) as http:
        await first_admin(http)
    async with browser(sso, "en-US,en;q=0.8") as http:
        landed = await sso_round_trip(http, sso.idp, subject="n", preferred_username="Sam")
        assert landed.status_code == 303, landed.text
        refreshed = await http.post("/api/auth/refresh")
        assert refreshed.status_code == 200, refreshed.text
        user = await account_id(http, bearer(refreshed))
    assert await notice_body(sso, user) == US


async def test_the_locale_the_sign_up_names_beats_the_header(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    user, _ = await sign_up(sso, "en-US", locale="de-DE")
    assert await notice_body(sso, user) == "Overdue since 02.12.2026"


async def test_a_malformed_locale_in_the_sign_up_is_refused_and_no_account_is_made(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    async with browser(sso, "en-US") as http:
        response = await http.post(
            "/api/auth/register",
            json={"username": "jordan", "password": PASSWORD, "invite_code": BOOTSTRAP_CODE,
                  "locale": "<script>"},
        )
    assert response.status_code == 422
    async with browser(sso, "en-US") as http:
        await first_admin(http)


@pytest.mark.parametrize("accept_language", [None, "*", "q=1;;,", "en;q=0", "x" * 2000])
async def test_without_a_usable_language_the_fallback_is_unchanged(tmp_path, accept_language):
    sso = await deploy(tmp_path, preferences=True)
    # A zone the header cannot name (an offset) is none too.
    user, headers = await sign_up(sso, accept_language, "+02:00")
    assert await notice_body(sso, user) == FALLBACK
    async with browser(sso, None) as http:
        me = (await http.get("/api/auth/me", headers=headers)).json()
    assert me["preferences"]["detected_locale"] is None
    assert me["preferences"]["detected_time_zone"] is None


async def test_a_chosen_date_format_beats_the_sign_up_locale(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    user, headers = await sign_up(sso, "en-US")
    async with browser(sso, None) as http:
        chosen = await http.patch("/api/auth/preferences", json={"date_format": "iso"}, headers=headers)
        assert chosen.status_code == 200, chosen.text
    assert await notice_body(sso, user) == "Overdue since 2026-12-02"


async def test_the_browsers_first_report_replaces_the_sign_up_locale(tmp_path):
    sso = await deploy(tmp_path, preferences=True)
    user, headers = await sign_up(sso, "en-US", "America/New_York")
    async with browser(sso, None) as http:
        me = (await http.get("/api/auth/me", headers=headers)).json()
        assert me["preferences"]["detected_locale"] == "en-US"
        assert me["preferences"]["detected_time_zone"] == "America/New_York"
        assert (me["preferences"]["date_format"], me["preferences"]["time_zone"]) == ("auto", None)
        reported = await http.patch(
            "/api/auth/preferences", json={"detected_locale": "de-DE", "detected_time_zone": "Europe/Berlin"},
            headers=headers,
        )
        assert reported.status_code == 200, reported.text
    assert await notice_body(sso, user) == "Overdue since 02.12.2026"
    async with browser(sso, None) as http:
        me = (await http.get("/api/auth/me", headers=headers)).json()
    assert me["preferences"]["detected_time_zone"] == "Europe/Berlin"


async def test_a_row_the_application_made_at_registration_keeps_what_it_holds(tmp_path):
    # An application's after_register_fn runs before the seed; what its row
    # already names stays, and only what it left empty is filled.
    async def write_preferences(user, db) -> None:
        await SQLPreferences(db, UserPreferences).change(user.id, {"detected_locale": "de-DE"})

    sso = await deploy(tmp_path, preferences=True, after_register_fn=write_preferences)
    user, headers = await sign_up(sso, "en-US", "America/New_York")
    async with browser(sso, None) as http:
        me = (await http.get("/api/auth/me", headers=headers)).json()
    assert (me["preferences"]["detected_locale"], me["preferences"]["detected_time_zone"]) == (
        "de-DE", "America/New_York",
    )
    assert await notice_body(sso, user) == "Overdue since 02.12.2026"


async def test_an_application_without_preferences_signs_up_as_before(tmp_path):
    sso = await deploy(tmp_path)
    async with browser(sso, "en-US") as http:
        response = await http.post(
            "/api/auth/register",
            json={"username": "jordan", "password": PASSWORD, "invite_code": BOOTSTRAP_CODE, "locale": "en-US"},
        )
    assert response.status_code == 200, response.text
