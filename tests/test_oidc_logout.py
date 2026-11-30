"""Signing out of a single sign-on session signs out at the provider too.

``POST /auth/logout`` ends the application's session as always; when that
session started with single sign-on it answers ``provider_logout_url``, the
provider's end-session endpoint with ``client_id`` and a
``post_logout_redirect_uri`` back to the login page. Everything else signs
out of the application only, as before.
"""

from __future__ import annotations

import time
from urllib.parse import parse_qs, urlsplit

import pytest

from inator_backend_kit.oidc import logout, provider

from inator_backend_kit.oidc.testing import FakeOidcProvider

from _oidc_deploy import (
    ORIGIN,
    SsoBrowserSession,
    deploy,
    first_admin,
    link,
    refreshed_user,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio


async def _with_linked_admin(tmp_path, **options):
    """An application whose admin linked an identity."""

    sso = await deploy(tmp_path, session_model=SsoBrowserSession, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
    return sso


async def _sign_in_by_sso(sso, browser) -> None:
    await sso_round_trip(browser, sso.idp, subject="misaka-sub")
    assert (await refreshed_user(browser))["username"] == "misaka"


async def _logout(browser) -> dict:
    response = await browser.post("/api/auth/logout")
    assert response.status_code == 200, response.text
    return response.json()


async def test_a_single_sign_on_session_is_sent_on_to_the_providers_end_session(tmp_path):
    sso = await _with_linked_admin(tmp_path)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        answer = await _logout(browser)
        # The application's session ended first, whatever the browser does next.
        assert await refreshed_user(browser) is None
    target = urlsplit(answer["provider_logout_url"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == sso.idp.base + "/end-session/"
    assert {k: v[0] for k, v in parse_qs(target.query).items()} == {
        "client_id": sso.idp.client_id,
        "post_logout_redirect_uri": ORIGIN + "/login",
    }


async def test_a_password_session_signs_out_of_the_application_only(tmp_path):
    sso = await deploy(tmp_path, session_model=SsoBrowserSession)
    async with sso.client() as browser:
        await first_admin(browser)
        assert await refreshed_user(browser) is not None
        assert await _logout(browser) == {"ok": True}
        assert await refreshed_user(browser) is None


async def test_switched_off_it_signs_out_of_the_application_only(tmp_path):
    sso = await _with_linked_admin(tmp_path, logout_at_provider=False)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        assert (await _logout(browser)).get("provider_logout_url") is None
        assert await refreshed_user(browser) is None


async def test_a_provider_without_an_end_session_endpoint_signs_out_of_the_application_only(
    tmp_path,
):
    idp = FakeOidcProvider(discovery_overrides={"end_session_endpoint": None})
    sso = await _with_linked_admin(tmp_path, idp=idp)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        assert (await _logout(browser)).get("provider_logout_url") is None
        assert await refreshed_user(browser) is None


async def test_a_provider_that_cannot_be_reached_does_not_fail_the_sign_out(tmp_path, monkeypatch):
    sso = await _with_linked_admin(tmp_path)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        # Past the discovery cache's hour, and the provider is down.
        monkeypatch.setattr(provider, "DISCOVERY_TTL_SECONDS", 0.0)
        sso.idp.failures["discovery"] = 503
        assert (await _logout(browser)).get("provider_logout_url") is None
        assert await refreshed_user(browser) is None


async def test_a_session_already_ended_is_not_sent_to_the_provider(tmp_path):
    sso = await _with_linked_admin(tmp_path)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        cookies = dict(browser.cookies)
        assert (await _logout(browser))["provider_logout_url"] is not None
        # The same refresh cookie again, as a second tab would present it.
        for name, value in cookies.items():
            browser.cookies.set(name, value)
        assert (await _logout(browser)).get("provider_logout_url") is None


async def test_a_plain_http_end_session_endpoint_is_not_followed(tmp_path):
    idp = FakeOidcProvider(discovery_overrides={"end_session_endpoint": "http://idp.test/end-session/"})
    sso = await _with_linked_admin(tmp_path, idp=idp)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        assert (await _logout(browser)).get("provider_logout_url") is None
        assert await refreshed_user(browser) is None


async def test_a_provider_that_hangs_holds_the_sign_out_only_briefly(tmp_path, monkeypatch):
    monkeypatch.setattr(logout, "DISCOVERY_TIMEOUT_SECONDS", 0.2)
    sso = await _with_linked_admin(tmp_path)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        # Past the discovery cache's hour: the sign-out must fetch it again.
        sso.idp.delays["discovery"] = 30
        monkeypatch.setattr(provider, "DISCOVERY_TTL_SECONDS", 0.0)
        started = time.monotonic()
        assert (await _logout(browser)).get("provider_logout_url") is None
        assert time.monotonic() - started < 5
        assert await refreshed_user(browser) is None


async def test_the_sign_out_reads_the_discovery_the_sign_in_fetched(tmp_path):
    sso = await _with_linked_admin(tmp_path)
    async with sso.client() as browser:
        await _sign_in_by_sso(sso, browser)
        # The provider cannot be reached any more, but its discovery is cached.
        sso.idp.failures["discovery"] = 503
        assert (await _logout(browser))["provider_logout_url"].startswith(sso.idp.base)
