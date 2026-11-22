"""Linking, unlinking and the password switches: nobody is left without a way in."""

from __future__ import annotations

import pytest

from _oidc_deploy import (
    PASSWORD,
    SLUG,
    configure,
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
        assert (await configure(http, admin, sso.idp)).status_code == 200
    return sso, admin


async def _methods(http, headers):
    response = await http.get("/api/auth/sign-in-methods", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _password_login(http, headers, enabled, password=PASSWORD):
    return await http.put(
        "/api/auth/password-login",
        json={"enabled": enabled, "current_password": password},
        headers=headers,
    )


async def _login(http, username, password=PASSWORD):
    return await http.post("/api/auth/login", json={"username": username, "password": password})


async def test_linking_needs_the_current_password(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        refused = await http.post(
            f"/api/auth/oidc/{SLUG}/link", json={"current_password": "wrong"}, headers=admin
        )
        assert refused.status_code == 400
        assert refused.json()["detail"]["code"] == "current_password_invalid"
        assert "inator_oidc_state" not in refused.headers.get("set-cookie", "")
        assert (await _methods(http, admin))["identities"] == []


async def test_a_link_shows_in_the_account_and_lands_on_it(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        done = await link(http, admin, sso.idp, subject="m", email="m@idp.test")
        assert landing(done) == ("/settings/account", {"sso_link": "linked"})
        methods = await _methods(http, admin)
    [identity] = methods["identities"]
    assert (identity["label"], identity["email"], identity["can_unlink"]) == ("Authentik", "m@idp.test", True)
    assert methods["linkable"] == []
    assert methods["can_disable_password"] is True


async def test_an_identity_linked_elsewhere_is_not_moved(tmp_path):
    sso, admin = await _ready(tmp_path)
    other = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="shared")
        done = await link(http, other, sso.idp, subject="shared")
        assert landing(done) == ("/settings/account", {"sso_link": "identity_in_use"})
        assert (await _methods(http, other))["identities"] == []
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="shared")
        assert (await refreshed_user(browser))["username"] == "misaka"


async def test_a_second_account_at_the_same_provider_is_refused(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="first")
        again = await http.post(
            f"/api/auth/oidc/{SLUG}/link", json={"current_password": PASSWORD}, headers=admin
        )
        assert again.status_code == 409


async def test_switching_ones_password_off_needs_a_linked_identity(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        refused = await _password_login(http, user, False)
        assert refused.status_code == 409
        assert refused.json()["detail"]["code"] == "last_sign_in_method"
        assert (await _login(http, "asuka")).status_code == 200
        await link(http, user, sso.idp, subject="asuka-sub")
        assert (await _password_login(http, user, False)).status_code == 200


async def test_a_switched_off_password_signs_nobody_in_and_tells_only_its_holder(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, user, sso.idp, subject="asuka-sub")
        await _password_login(http, user, False)
        right = await _login(http, "asuka")
        wrong = await _login(http, "asuka", "not the password")
    assert (right.status_code, right.json()["detail"]["code"]) == (403, "password_login_disabled")
    assert (wrong.status_code, wrong.json()["detail"]["code"]) == (401, "invalid_credentials")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="asuka-sub")
        assert (await refreshed_user(browser))["username"] == "asuka"


async def test_the_last_way_in_cannot_be_unlinked(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, user, sso.idp, subject="asuka-sub")
        await _password_login(http, user, False)
        [identity] = (await _methods(http, user))["identities"]
        assert identity["can_unlink"] is False
        refused = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=user,
        )
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "last_sign_in_method")
        # With the password back on, it can go.
        await _password_login(http, user, True)
        gone = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=user,
        )
        assert gone.status_code == 200, gone.text
        assert gone.json()["identities"] == []
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="asuka-sub")
        assert landing(done) == ("/login", {"sso_error": "not_linked"})


async def test_nobody_unlinks_another_accounts_identity(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        [identity] = (await _methods(http, admin))["identities"]
        refused = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=user,
        )
        assert refused.status_code == 404
        assert len((await _methods(http, admin))["identities"]) == 1


async def test_an_admin_cannot_switch_instance_passwords_off_without_their_own_identity(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        refused = await http.patch("/api/admin/sso", json={"password_login": False}, headers=admin)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "password_login_lockout")
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
        assert settings["password_login"] is True
        assert settings["password_login_lockout"].startswith("Link your own account")
        assert (await _login(http, "misaka")).status_code == 200


async def test_instance_passwords_off_leaves_sso_and_refuses_password_paths(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        switched = await http.patch("/api/admin/sso", json={"password_login": False}, headers=admin)
        assert switched.status_code == 200, switched.text
        assert (await http.get("/api/auth/sign-in-options")).json()["password_login"] is False
        for username in ("misaka", "asuka"):
            refused = await _login(http, username)
            assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "password_login_disabled")
        # Refused before any password is checked: a wrong one hears the same.
        guessed = await _login(http, "misaka", "a guess")
        assert (guessed.status_code, guessed.json()["detail"]["code"]) == (403, "password_login_disabled")
        code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
        registered = await http.post(
            "/api/auth/register",
            json={"username": "newbie", "password": PASSWORD, "invite_code": code},
        )
        assert registered.status_code == 403
        # And SSO can no longer be switched off under them.
        provider = (await http.get("/api/admin/sso", headers=admin)).json()["provider"]
        off = await http.patch(
            "/api/admin/sso", json={"provider": {**provider, "enabled": False}}, headers=admin
        )
        assert off.status_code == 409
        moved = await http.patch(
            "/api/admin/sso",
            json={"provider": {**provider, "issuer": "https://elsewhere.test/"}}, headers=admin,
        )
        assert moved.status_code == 409
    assert user  # asuka's account still exists; only the password path is closed
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="m")
        assert (await refreshed_user(browser))["username"] == "misaka"


async def test_break_glass_lets_only_admins_use_their_password(tmp_path, monkeypatch):
    monkeypatch.setenv("PASSWORD_LOGIN_BREAK_GLASS", "1")
    sso, admin = await _ready(tmp_path)
    await invited(sso, admin, "asuka")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        await http.patch("/api/admin/sso", json={"password_login": False}, headers=admin)
        assert (await _login(http, "misaka")).status_code == 200
        assert (await _login(http, "asuka")).status_code == 403


async def test_only_admins_see_or_change_sso_settings(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "asuka")
    async with sso.client() as http:
        assert (await http.get("/api/admin/sso", headers=user)).status_code == 403
        assert (await http.patch("/api/admin/sso", json={"registration": True}, headers=user)).status_code == 403
        assert (await http.get("/api/admin/sso", headers=admin)).json()["registration"] is False


@pytest.mark.parametrize("issuer", ["http://idp.test/", "ftp://idp.test/", "https://idp.test/?x=1", "not a url"])
async def test_an_issuer_that_is_not_plain_https_is_refused(tmp_path, issuer):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        provider = (await http.get("/api/admin/sso", headers=admin)).json()["provider"]
        refused = await http.patch(
            "/api/admin/sso", json={"provider": {**provider, "issuer": issuer}}, headers=admin
        )
        assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "sso_setting_invalid")


async def test_the_admin_test_reports_what_is_wrong(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        ok = (await http.post("/api/admin/sso/test", json={"issuer": sso.idp.issuer}, headers=admin)).json()
        assert (ok["ok"], ok["algorithms"]) == (True, ["RS256"])
        sso.idp.algorithms = ("HS256",)
        hs = (await http.post("/api/admin/sso/test", json={"issuer": sso.idp.issuer}, headers=admin)).json()
        assert hs["ok"] is False and "signing key" in hs["error"]
        sso.idp.failures["discovery"] = 404
        down = (await http.post("/api/admin/sso/test", json={"issuer": sso.idp.issuer}, headers=admin)).json()
        assert down["ok"] is False and "404" in down["error"]
