"""Single sign-on against a fake provider (local JWKS, no network)."""

from __future__ import annotations

import time

import pytest
from joserfc.jwk import OctKey
from sqlalchemy import select

from inator_backend_kit.oidc.testing import FakeOidcProvider, other_rsa_key

from _oidc_deploy import (
    PASSWORD,
    SLUG,
    START,
    User,
    deploy,
    first_admin,
    invited,
    landing,
    link,
    refreshed_user,
    sso_round_trip,
)

pytestmark = pytest.mark.asyncio


async def _ready(tmp_path, **options):
    sso = await deploy(tmp_path, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
    return sso, admin


async def test_a_linked_identity_signs_its_account_in(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="misaka-sub")
        assert landing(done) == ("/", {})
        assert (await refreshed_user(browser))["username"] == "misaka"


async def test_the_next_path_is_kept_only_when_it_is_same_origin(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="s")
    async with sso.client() as browser:
        kept = await sso_round_trip(browser, sso.idp, start=START + "?next=/things/7", subject="s")
        assert landing(kept)[0] == "/things/7"
        dropped = await sso_round_trip(browser, sso.idp, start=START + "?next=//evil.test/x", subject="s")
        assert landing(dropped)[0] == "/"


async def test_an_unknown_identity_is_refused_while_auto_registration_is_off(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="stranger")
        assert landing(done) == ("/login", {"sso_error": "not_linked"})
        assert await refreshed_user(browser) is None


async def test_an_email_match_never_joins_an_existing_account(tmp_path):
    sso, admin = await _ready(tmp_path, registration=True)
    async with sso.client() as http:
        await http.patch("/api/auth/me", json={"email": "misaka@example.org"}, headers=admin)
    async with sso.client() as browser:
        done = await sso_round_trip(
            browser, sso.idp, subject="other", email="misaka@example.org",
            preferred_username="misaka",
        )
        assert landing(done)[0] == "/"
        me = await refreshed_user(browser)
    # A new account: not misaka, no password, and without the taken address.
    assert me["username"] == "misaka-2"
    assert me["email"] is None
    async with sso.sessions() as db:
        new = (await db.execute(select(User).where(User.username == "misaka-2"))).scalar_one()
        assert new.password_hash == ""


async def test_auto_registration_makes_an_account_without_a_password(tmp_path):
    sso, admin = await _ready(tmp_path, registration=True)
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="n", preferred_username="Rei Ayanami",
                             email="rei@example.org")
        me = await refreshed_user(browser)
        assert (me["username"], me["email"]) == ("rei-ayanami", "rei@example.org")
        # No password signs it in, the empty one included.
        for password in ("", PASSWORD):
            refused = await browser.post("/api/auth/login", json={"username": "rei-ayanami", "password": password or "x"})
            assert refused.status_code == 401
            assert refused.json()["detail"]["code"] == "invalid_credentials"


async def test_an_unverified_email_is_not_copied(tmp_path):
    sso, admin = await _ready(tmp_path, registration=True)
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="u", email="x@example.org", email_verified=False)
        assert (await refreshed_user(browser))["email"] is None


async def test_a_disabled_account_cannot_sign_in_by_sso(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "shinji")
    async with sso.client() as http:
        await link(http, user, sso.idp, subject="shinji-sub")
        users = (await http.get("/api/admin/users", headers=admin)).json()
        shinji = next(u for u in users if u["username"] == "shinji")
        assert (await http.post(f"/api/admin/users/{shinji['id']}/disable", headers=admin)).status_code == 200
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="shinji-sub")
        assert landing(done) == ("/login", {"sso_error": "account_disabled"})
        assert await refreshed_user(browser) is None


async def test_a_callback_needs_the_cookie_of_the_browser_that_started_it(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="s")
    async with sso.client() as victim, sso.client("198.51.100.9") as attacker:
        started = await attacker.get(START)
        code_url = sso.idp.authorize(started.headers["location"], subject="s")
        # The attacker's code in the victim's browser: no matching state cookie.
        assert landing(await victim.get(code_url)) == ("/login", {"sso_error": "state_invalid"})
        assert await refreshed_user(victim) is None


async def test_a_callback_is_accepted_once(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="s")
    async with sso.client() as browser:
        started = await browser.get(START)
        cookie = browser.cookies.get("inator_oidc_state")
        code_url = sso.idp.authorize(started.headers["location"], subject="s")
        assert landing(await browser.get(code_url))[0] == "/"
        browser.cookies.set("inator_oidc_state", cookie, path=f"/api/auth/oidc/{SLUG}/callback")
        assert landing(await browser.get(code_url)) == ("/login", {"sso_error": "state_invalid"})


async def test_a_tampered_state_is_refused(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as browser:
        started = await browser.get(START)
        code_url = sso.idp.authorize(started.headers["location"])
        forged = code_url.replace("state=", "state=x")
        assert landing(await browser.get(forged)) == ("/login", {"sso_error": "state_invalid"})


def _bad_token_cases():
    now = int(time.time())
    return {
        "another audience": {"id_token_claims": {"aud": "someone-else"}},
        "another issuer": {"id_token_claims": {"iss": "https://evil.test/"}},
        "a stale nonce": {"id_token_claims": {"nonce": "replayed"}},
        "no nonce": {"id_token_claims": {"nonce": None}},
        "expired": {"id_token_claims": {"exp": now - 120, "iat": now - 600}},
        "issued in the future": {"id_token_claims": {"iat": now + 600, "exp": now + 900}},
        "several audiences without azp": {"id_token_claims": {"aud": ["app-client", "other"]}},
        "another client's azp": {"id_token_claims": {"azp": "someone-else"}},
        "no subject": {"id_token_claims": {"sub": None}},
        "a key outside the JWKS": {"sign_with": other_rsa_key()},
        "HS256 with the client id": {
            "sign_with": OctKey.import_key(b"app-client" * 4),
            "sign_header": {"alg": "HS256"},
        },
    }


@pytest.mark.parametrize("case", list(_bad_token_cases()))
async def test_an_id_token_that_fails_a_check_signs_nobody_in(tmp_path, case):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="subject-1")
    for name, value in _bad_token_cases()[case].items():
        setattr(sso.idp, name, value)
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="subject-1")
        assert landing(done) == ("/login", {"sso_error": "token_invalid"})
        assert await refreshed_user(browser) is None


async def test_a_new_fake_provider_is_not_checked_against_the_last_ones_key(tmp_path):
    # An app's JWKS cache outlives one test (a module-level app run once per
    # database leg): the next test's fresh provider at the same issuer must
    # still sign in, as a real provider's new key comes under a new kid.
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="s")
    sso.idp.key = FakeOidcProvider().key
    async with sso.client() as browser:
        assert landing(await sso_round_trip(browser, sso.idp, subject="s"))[0] == "/"


async def test_a_rotated_signing_key_is_fetched_again(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="s")
    sso.idp.rotate_key()
    async with sso.client() as browser:
        assert landing(await sso_round_trip(browser, sso.idp, subject="s"))[0] == "/"


async def test_the_provider_saying_no_is_reported(tmp_path):
    sso, _ = await _ready(tmp_path)
    async with sso.client() as browser:
        cancelled = await sso_round_trip(browser, sso.idp, deny=True)
        assert landing(cancelled) == ("/login", {"sso_error": "cancelled"})
        sso.idp.failures["token"] = 500
        failed = await sso_round_trip(browser, sso.idp)
        assert landing(failed) == ("/login", {"sso_error": "provider_error"})


async def test_a_confidential_client_authenticates_with_its_secret(tmp_path):
    sso, admin = await _ready(tmp_path, client_secret="s3cret-from-env")
    async with sso.client() as http:
        assert (await link(http, admin, sso.idp, subject="s")).status_code == 303
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
    assert settings["client_secret_set"] is True
    assert "s3cret-from-env" not in str(settings)


async def test_a_wrong_client_secret_is_a_provider_error(tmp_path):
    sso = await deploy(tmp_path, idp=FakeOidcProvider(client_secret="right"), client_secret="wrong")
    async with sso.client() as http:
        admin = await first_admin(http)
        started = await http.post(f"/api/auth/oidc/{SLUG}/link", json={"current_password": PASSWORD}, headers=admin)
        done = await http.get(sso.idp.authorize(started.json()["authorize_url"]))
        assert landing(done) == ("/settings/account", {"sso_link": "provider_error"})


@pytest.mark.parametrize("options", [{"configured": False}, {"enabled": False}])
async def test_sso_is_not_offered_until_the_environment_enables_it(tmp_path, options):
    sso = await deploy(tmp_path, **options)
    async with sso.client() as http:
        await first_admin(http)
        assert (await http.get("/api/auth/sign-in-options")).json() == {
            "password_login": True, "providers": [],
        }
        assert landing(await http.get(START)) == ("/login", {"sso_error": "not_configured"})


async def test_an_enabled_provider_is_offered_under_its_button_label(tmp_path):
    sso = await deploy(tmp_path)
    async with sso.client() as http:
        options = (await http.get("/api/auth/sign-in-options")).json()
    assert options["providers"] == [{"slug": SLUG, "label": "Authentik", "start_url": START}]


async def test_auto_registration_turns_a_cyrillic_name_into_a_latin_username(tmp_path):
    sso, admin = await _ready(tmp_path, registration=True)
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="y", preferred_username="Юлія Їжак")
        assert (await refreshed_user(browser))["username"] == "yuliia-yizhak"
    async with sso.client("198.51.100.4") as other:
        await sso_round_trip(other, sso.idp, subject="y2", preferred_username="ЮЛІЯ ЇЖАК")
        assert (await refreshed_user(other))["username"] == "yuliia-yizhak-2"


async def test_the_first_account_is_never_made_by_sign_on(tmp_path):
    sso = await deploy(tmp_path, registration=True)
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="first", preferred_username="misaka")
        assert landing(done) == ("/login", {"sso_error": "registration_unavailable"})
        assert await refreshed_user(browser) is None
    async with sso.sessions() as db:
        assert (await db.execute(select(User))).scalars().all() == []


async def test_a_provider_endpoint_over_plain_http_is_refused(tmp_path):
    sso, admin = await _ready(tmp_path)
    sso.idp.discovery_overrides["token_endpoint"] = sso.idp.base.replace("https://", "http://") + "/token"
    async with sso.client() as http:
        test = (await http.post("/api/admin/sso/test", headers=admin)).json()
        assert test["ok"] is False and "token_endpoint" in test["error"]
        assert landing(await http.get(START)) == ("/login", {"sso_error": "provider_error"})


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("step", ["start", "callback"])
async def test_a_slug_no_cookie_path_can_carry_is_refused_by_name(tmp_path, configured, step):
    # The state cookie lives on the callback's path, so a slug with a control
    # character used to reach http.cookies and answer 500 to anyone, signed
    # in or not, SSO on or off.
    sso = await deploy(tmp_path, configured=configured)
    async with sso.client() as http:
        await first_admin(http)
        response = await http.get(f"/api/auth/oidc/x%00y/{step}")
        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["path", "slug"]]


@pytest.mark.parametrize("configured", [True, False])
async def test_linking_with_a_slug_no_cookie_path_can_carry_is_refused_by_name(
    tmp_path, configured
):
    sso = await deploy(tmp_path, configured=configured)
    async with sso.client() as http:
        admin = await first_admin(http)
        response = await http.post(
            "/api/auth/oidc/x%00y/link", json={"current_password": PASSWORD}, headers=admin
        )
        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["path", "slug"]]
