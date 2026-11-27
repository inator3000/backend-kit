"""How each browser session signed in, in the account's sessions list.

``BrowserSessionSignInMixin`` keeps the sign-in method (``password`` or
``sso``) and, for single sign-on, the provider's name. Every way the kit
starts a session records it; a refresh keeps it. Wired against the fake
provider of ``_oidc_deploy`` (bootstrap registration, invites, password
login and single sign-on in one application).
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from inator_backend_kit import BrowserSessionClientMixin, BrowserSessionSignInMixin, UUIDv7BrowserSessionMixin

from _oidc_deploy import (
    PASSWORD,
    Base,
    BrowserSession,
    bearer,
    deploy,
    first_admin,
    invited,
    link,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio

EDGE_MAC = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)


class SignInBrowserSession(
    UUIDv7BrowserSessionMixin, BrowserSessionClientMixin, BrowserSessionSignInMixin, Base
):
    __tablename__ = "sign_in_browser_sessions"


async def _ready(tmp_path, **options):
    sso = await deploy(tmp_path, session_model=SignInBrowserSession, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
    return sso, admin


async def _sessions(http: AsyncClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    response = await http.get("/api/auth/sessions", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _refreshed(http: AsyncClient) -> dict[str, str]:
    response = await http.post("/api/auth/refresh")
    assert response.status_code == 200, response.text
    return bearer(response)


def _method(session: dict[str, Any]) -> tuple[Any, Any]:
    return session["auth_method"], session["auth_provider"]


async def test_registration_and_password_login_are_password_sessions(tmp_path):
    sso, admin = await _ready(tmp_path)
    # The bootstrap registration's own session.
    async with sso.client() as http:
        (bootstrap,) = await _sessions(http, admin)
    assert _method(bootstrap) == ("password", None)

    # An invited registration, then a plain password login of that account.
    shinji = await invited(sso, admin, "shinji")
    async with sso.client("198.51.100.9") as laptop:
        login = await laptop.post(
            "/api/auth/login", json={"username": "shinji", "password": PASSWORD}
        )
        assert login.status_code == 200, login.text
        sessions = await _sessions(laptop, bearer(login))
    assert len(sessions) == 2
    assert [_method(one) for one in sessions] == [("password", None)] * 2
    async with sso.client() as http:
        assert [_method(one) for one in await _sessions(http, shinji)] == [("password", None)] * 2


async def test_single_sign_on_names_the_provider(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
    async with sso.client("192.0.2.33") as browser:
        browser.headers["User-Agent"] = EDGE_MAC
        await sso_round_trip(browser, sso.idp, subject="misaka-sub")
        sessions = await _sessions(browser, await _refreshed(browser))
    this = next(one for one in sessions if one["current"])
    other = next(one for one in sessions if not one["current"])
    assert _method(this) == ("sso", "Authentik")
    assert _method(other) == ("password", None)


async def test_an_sso_session_has_its_browser_before_any_refresh(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="misaka-sub")
    async with sso.client("192.0.2.34") as browser:
        browser.headers["User-Agent"] = EDGE_MAC
        await sso_round_trip(browser, sso.idp, subject="misaka-sub")
    async with sso.client() as http:
        sessions = await _sessions(http, admin)
    sso_session = next(one for one in sessions if one["auth_method"] == "sso")
    assert (sso_session["ip_address"], sso_session["browser"]) == ("192.0.2.34", "Edge")


async def test_an_auto_registered_account_signed_in_by_sso(tmp_path):
    sso, _admin = await _ready(tmp_path, registration=True)
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="n", preferred_username="rei")
        (session,) = await _sessions(browser, await _refreshed(browser))
    assert _method(session) == ("sso", "Authentik")


async def test_a_refresh_keeps_how_the_session_signed_in(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="misaka-sub")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="misaka-sub")
        for _ in range(3):
            headers = await _refreshed(browser)
        sessions = await _sessions(browser, headers)
    assert _method(next(one for one in sessions if one["current"])) == ("sso", "Authentik")
    async with sso.client() as http:
        # The bootstrap browser refreshes too: still a password session.
        listed = await _sessions(http, admin)
    assert sorted(_method(one)[0] for one in listed) == ["password", "sso"]


async def test_an_older_session_or_an_unknown_method_lists_none(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client("198.51.100.20") as phone:
        login = await phone.post("/api/auth/login", json={"username": "misaka", "password": PASSWORD})
        assert login.status_code == 200
    async with sso.sessions() as db:
        # One from before the columns existed, one written by a later kit.
        rows = (await db.execute(SignInBrowserSession.__table__.select())).all()
        older, later = rows
        await db.execute(
            update(SignInBrowserSession)
            .where(SignInBrowserSession.id == older.id)
            .values(auth_method=None, auth_provider=None)
        )
        await db.execute(
            update(SignInBrowserSession)
            .where(SignInBrowserSession.id == later.id)
            .values(auth_method="passkey", auth_provider=None)
        )
        await db.commit()
    async with sso.client() as http:
        sessions = await _sessions(http, admin)
    assert [_method(one) for one in sessions] == [(None, None), (None, None)]


async def test_without_the_mixin_the_list_has_no_method(tmp_path):
    sso = await deploy(tmp_path, session_model=BrowserSession)
    async with sso.client() as http:
        admin = await first_admin(http)
        (session,) = await _sessions(http, admin)
    assert _method(session) == (None, None)


async def test_nobody_sees_how_another_account_signed_in(tmp_path):
    sso, admin = await _ready(tmp_path)
    shinji = await invited(sso, admin, "shinji")
    async with sso.client() as http:
        await link(http, shinji, sso.idp, subject="shinji-sub")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="shinji-sub")
    async with sso.client() as http:
        mine = await _sessions(http, admin)
    assert [_method(one) for one in mine] == [("password", None)]


async def test_only_single_sign_on_names_a_provider(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.sessions() as db:
        # A provider stored next to a password sign-in is not the session's.
        await db.execute(update(SignInBrowserSession).values(auth_provider="Authentik"))
        await db.commit()
    async with sso.client() as http:
        (session,) = await _sessions(http, admin)
    assert _method(session) == ("password", None)


async def test_a_provider_name_longer_than_the_column_is_cut_to_fit(tmp_path):
    # ProviderSettings built in code is not checked as OIDC_BUTTON_LABEL is.
    label = "Authentik at the Example Household Identity Service, second floor"
    assert len(label) > 64
    sso, admin = await _ready(tmp_path, label=label)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="misaka-sub")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="misaka-sub")
        sessions = await _sessions(browser, await _refreshed(browser))
    assert _method(next(one for one in sessions if one["current"])) == ("sso", label[:64])
