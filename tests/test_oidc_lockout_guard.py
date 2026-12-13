"""Linking, unlinking, removing a password and PASSWORD_LOGIN: nobody is left without a way in."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from _oidc_deploy import (
    PASSWORD,
    SLUG,
    OidcIdentity,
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


async def _methods(http, headers):
    response = await http.get("/api/auth/sign-in-methods", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _remove_password(http, headers, password=PASSWORD):
    return await http.post(
        "/api/auth/password/remove", json={"current_password": password}, headers=headers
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
    assert methods["can_remove_password"] is True


async def test_an_identity_linked_elsewhere_is_not_moved(tmp_path):
    sso, admin = await _ready(tmp_path)
    other = await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="shared")
        done = await link(http, other, sso.idp, subject="shared")
        assert landing(done) == ("/settings/account", {"sso_link": "identity_in_use"})
        assert (await _methods(http, other))["identities"] == []
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="shared")
        assert (await refreshed_user(browser))["username"] == "jordan"


async def test_a_second_account_at_the_same_provider_is_refused(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="first")
        again = await http.post(
            f"/api/auth/oidc/{SLUG}/link", json={"current_password": PASSWORD}, headers=admin
        )
        assert again.status_code == 409


async def test_removing_ones_password_needs_a_linked_identity(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    async with sso.client() as http:
        assert (await _methods(http, user))["can_remove_password"] is False
        refused = await _remove_password(http, user)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "last_sign_in_method")
        assert (await _login(http, "casey")).status_code == 200
        await link(http, user, sso.idp, subject="casey-sub")
        removed = await _remove_password(http, user)
        assert removed.status_code == 200, removed.text
        assert removed.json()["has_password"] is False


async def test_a_removed_password_signs_nobody_in_and_sso_still_does(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, user, sso.idp, subject="casey-sub")
        await _remove_password(http, user)
        old = await _login(http, "casey")
    assert (old.status_code, old.json()["detail"]["code"]) == (401, "invalid_credentials")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="casey-sub")
        assert (await refreshed_user(browser))["username"] == "casey"


async def test_removing_a_password_needs_the_password(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        refused = await _remove_password(http, admin, "wrong")
        assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "current_password_invalid")
        assert (await _login(http, "jordan")).status_code == 200


async def test_the_last_way_in_cannot_be_unlinked(tmp_path):
    sso, admin = await _ready(tmp_path, registration=True)
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="sso-only", preferred_username="sam")
        refreshed = await browser.post("/api/auth/refresh")
        headers = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
        [identity] = (await _methods(browser, headers))["identities"]
        assert identity["can_unlink"] is False
    async with sso.client() as http:
        # A password-less account cannot confirm anything with one either.
        refused = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": "anything"}, headers=headers,
        )
        assert refused.status_code == 400
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="sso-only")
        assert (await refreshed_user(browser))["username"] == "sam"


async def test_with_passwords_off_an_admins_only_identity_cannot_be_unlinked(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    second = await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        # A second admin keeps PASSWORD_LOGIN=off in effect after the first unlinks.
        users = (await http.get("/api/admin/users", headers=admin)).json()
        casey = next(u for u in users if u["username"] == "casey")
        promoted = await http.patch(
            f"/api/admin/users/{casey['id']}", json={"is_admin": True}, headers=admin
        )
        assert promoted.status_code == 200, promoted.text
        await link(http, second, sso.idp, subject="a")
        [identity] = (await _methods(http, admin))["identities"]
        assert identity["can_unlink"] is False
        refused = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=admin,
        )
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "last_sign_in_method")
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="m")
        assert (await refreshed_user(browser))["username"] == "jordan"


async def test_an_identity_can_go_while_the_password_remains(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        [identity] = (await _methods(http, admin))["identities"]
        assert identity["can_unlink"] is True
        gone = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=admin,
        )
        assert gone.status_code == 200, gone.text
        assert gone.json()["identities"] == []
    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject="m")
        assert landing(done) == ("/login", {"sso_error": "not_linked"})


async def test_nobody_unlinks_another_accounts_identity(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        [identity] = (await _methods(http, admin))["identities"]
        refused = await http.post(
            f"/api/auth/identities/{identity['id']}/unlink",
            json={"current_password": PASSWORD}, headers=user,
        )
        assert refused.status_code == 404
        assert len((await _methods(http, admin))["identities"]) == 1


async def test_password_login_off_waits_until_an_admin_has_linked_their_account(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    async with sso.client() as http:
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
        assert (settings["password_login"], settings["password_login_effective"]) == (False, True)
        assert settings["password_login_lockout"].startswith("no admin has linked")
        assert (await _login(http, "jordan")).status_code == 200
        await link(http, admin, sso.idp, subject="m")
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
        assert (settings["password_login_effective"], settings["password_login_lockout"]) == (False, None)


async def test_password_login_off_has_no_effect_while_sso_is_off(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False, enabled=False)
    async with sso.client() as http:
        assert (await _login(http, "jordan")).status_code == 200
        assert (await http.get("/api/auth/sign-in-options")).json()["password_login"] is True


async def test_instance_passwords_off_leaves_sso_and_refuses_password_paths(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
        assert (await http.get("/api/auth/sign-in-options")).json()["password_login"] is False
        for username in ("jordan", "casey"):
            refused = await _login(http, username)
            assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "password_login_disabled")
        # Refused before any password is checked: a wrong one hears the same.
        guessed = await _login(http, "jordan", "a guess")
        assert (guessed.status_code, guessed.json()["detail"]["code"]) == (403, "password_login_disabled")
        registered = await http.post(
            "/api/auth/register",
            json={"username": "newbie", "password": PASSWORD, "invite_code": code},
        )
        assert registered.status_code == 403
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="m")
        assert (await refreshed_user(browser))["username"] == "jordan"


async def test_break_glass_lets_only_admins_use_their_password(tmp_path, monkeypatch):
    monkeypatch.setenv("PASSWORD_LOGIN_BREAK_GLASS", "1")
    sso, admin = await _ready(tmp_path, password_login=False)
    await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        assert (await _login(http, "jordan")).status_code == 200
        assert (await _login(http, "casey")).status_code == 403
        assert (await http.get("/api/admin/sso", headers=admin)).json()["break_glass"] is True
        # The provider may be the thing that is down: the login page keeps the form.
        assert (await http.get("/api/auth/sign-in-options")).json()["password_login"] is True


async def test_break_glass_is_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("PASSWORD_LOGIN_BREAK_GLASS", raising=False)
    sso, admin = await _ready(tmp_path, password_login=False)
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        assert (await _login(http, "jordan")).status_code == 403
        assert (await http.get("/api/admin/sso", headers=admin)).json()["break_glass"] is False


async def test_only_admins_see_sso_settings_and_nobody_can_change_them(tmp_path):
    sso, admin = await _ready(tmp_path, client_secret="s3cret-from-env")
    user = await invited(sso, admin, "casey")
    async with sso.client() as http:
        assert (await http.get("/api/admin/sso", headers=user)).status_code == 403
        assert (await http.post("/api/admin/sso/test", headers=user)).status_code == 403
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
        changed = await http.patch("/api/admin/sso", json={"registration": True}, headers=admin)
    assert changed.status_code == 405
    assert (settings["configured"], settings["enabled"], settings["label"]) == (True, True, "Authentik")
    assert settings["issuer"] == sso.idp.issuer
    assert settings["client_secret_set"] is True and "s3cret-from-env" not in str(settings)
    assert settings["redirect_uri"].endswith(f"/api/auth/oidc/{SLUG}/callback")


async def test_the_admin_test_reports_what_is_wrong(tmp_path):
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        ok = (await http.post("/api/admin/sso/test", headers=admin)).json()
        assert (ok["ok"], ok["algorithms"]) == (True, ["RS256"])
        sso.idp.algorithms = ("HS256",)
        hs = (await http.post("/api/admin/sso/test", headers=admin)).json()
        assert hs["ok"] is False and "pick a signing key in the provider" in hs["error"]
        sso.idp.algorithms = ("RS256",)
        sso.idp.failures["discovery"] = 404
        down = (await http.post("/api/admin/sso/test", headers=admin)).json()
        assert down["ok"] is False and "404" in down["error"]


async def test_the_admin_test_says_when_nothing_is_configured(tmp_path):
    sso, admin = await _ready(tmp_path, configured=False)
    async with sso.client() as http:
        out = (await http.post("/api/admin/sso/test", headers=admin)).json()
    assert out["ok"] is False and "OIDC_ISSUER" in out["error"]


async def test_a_non_admins_link_does_not_switch_passwords_off(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    user = await invited(sso, admin, "casey")
    async with sso.client() as http:
        await link(http, user, sso.idp, subject="a")
        assert (await _login(http, "jordan")).status_code == 200
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
    assert settings["password_login_effective"] is True
    assert settings["password_login_lockout"].startswith("no admin has linked")


async def test_an_admins_link_at_another_issuer_does_not_switch_passwords_off(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    async with sso.sessions() as db:
        jordan = (await db.execute(select(User).where(User.username == "jordan"))).scalar_one()
        db.add(OidcIdentity(
            user_id=jordan.id, provider="old", issuer="https://old-idp.test/", subject="m",
        ))
        await db.commit()
    async with sso.client() as http:
        assert (await _login(http, "jordan")).status_code == 200


async def test_passwords_come_back_when_the_only_linked_admin_is_disabled(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    second = await invited(sso, admin, "casey")
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
        casey = next(u for u in users if u["username"] == "casey")
        await http.patch(f"/api/admin/users/{casey['id']}", json={"is_admin": True}, headers=admin)
        await link(http, second, sso.idp, subject="a")
        assert (await _login(http, "jordan")).status_code == 403
        disabled = await http.post(f"/api/admin/users/{casey['id']}/disable", headers=admin)
        assert disabled.status_code == 200, disabled.text
        assert (await _login(http, "jordan")).status_code == 200


async def test_the_admin_page_counts_the_accounts_sso_cannot_sign_in(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    await invited(sso, admin, "casey")
    await invited(sso, admin, "shinji")
    async with sso.client() as http:
        before = (await http.get("/api/admin/sso", headers=admin)).json()
        await link(http, admin, sso.idp, subject="m")
        after = (await http.get("/api/admin/sso", headers=admin)).json()
    assert before["accounts_without_sso"] == 3
    # Password sign-in is off now: casey and shinji have no way in.
    assert (after["password_login_effective"], after["accounts_without_sso"]) == (False, 2)


async def test_a_disabled_owner_cannot_finish_a_link(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    async with sso.client("198.51.100.20") as http:
        started = await http.post(
            f"/api/auth/oidc/{SLUG}/link", json={"current_password": PASSWORD}, headers=user
        )
        assert started.status_code == 200, started.text
        async with sso.client() as admin_http:
            users = (await admin_http.get("/api/admin/users", headers=admin)).json()
            casey = next(u for u in users if u["username"] == "casey")
            await admin_http.post(f"/api/admin/users/{casey['id']}/disable", headers=admin)
        done = await http.get(sso.idp.authorize(started.json()["authorize_url"], subject="a"))
        assert landing(done) == ("/settings/account", {"sso_link": "account_disabled"})
    async with sso.sessions() as db:
        assert (await db.execute(select(OidcIdentity))).scalars().all() == []


async def _old_identity(sso, username):
    """An identity at an issuer the instance no longer uses (OIDC_ISSUER moved)."""

    async with sso.sessions() as db:
        user = (
            await db.execute(select(User).where(User.username == username))
        ).scalar_one()
        db.add(
            OidcIdentity(
                user_id=user.id,
                provider="old",
                issuer="https://old-idp.test/",
                subject=username,
            )
        )
        await db.commit()


async def test_an_identity_at_a_previous_issuer_is_no_way_in_for_removing_the_password(
    tmp_path,
):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    await _old_identity(sso, "casey")
    async with sso.client() as http:
        assert (await _methods(http, user))["can_remove_password"] is False
        refused = await _remove_password(http, user)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (
            409,
            "last_sign_in_method",
        )
        assert (await _login(http, "casey")).status_code == 200


async def test_an_identity_at_a_previous_issuer_is_no_way_in_for_unlinking(tmp_path):
    sso, admin = await _ready(tmp_path, password_login=False)
    second = await invited(sso, admin, "casey")
    await _old_identity(sso, "jordan")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        users = (await http.get("/api/admin/users", headers=admin)).json()
        casey = next(u for u in users if u["username"] == "casey")
        await http.patch(
            f"/api/admin/users/{casey['id']}", json={"is_admin": True}, headers=admin
        )
        await link(http, second, sso.idp, subject="a")
        identities = (await _methods(http, admin))["identities"]
        current = next(i for i in identities if i["provider"] != "old")
        assert current["can_unlink"] is False
        refused = await http.post(
            f"/api/auth/identities/{current['id']}/unlink",
            json={"current_password": PASSWORD},
            headers=admin,
        )
        assert (refused.status_code, refused.json()["detail"]["code"]) == (
            409,
            "last_sign_in_method",
        )
    async with sso.client() as browser:
        await sso_round_trip(browser, sso.idp, subject="m")
        assert (await refreshed_user(browser))["username"] == "jordan"


async def test_the_count_skips_disabled_accounts_and_ignores_links_at_a_previous_issuer(
    tmp_path,
):
    sso, admin = await _ready(tmp_path)
    await invited(sso, admin, "casey")
    await invited(sso, admin, "kaworu")
    await _old_identity(sso, "casey")
    async with sso.client() as http:
        await link(http, admin, sso.idp, subject="m")
        users = (await http.get("/api/admin/users", headers=admin)).json()
        kaworu = next(u for u in users if u["username"] == "kaworu")
        disabled = await http.post(
            f"/api/admin/users/{kaworu['id']}/disable", headers=admin
        )
        assert disabled.status_code == 200, disabled.text
        settings = (await http.get("/api/admin/sso", headers=admin)).json()
    # casey is linked only at the old issuer; kaworu cannot sign in anyway.
    assert settings["accounts_without_sso"] == 1


async def test_two_links_started_together_leave_one_identity_per_issuer(tmp_path):
    sso, admin = await _ready(tmp_path)
    user = await invited(sso, admin, "casey")
    async with (
        sso.client("198.51.100.21") as first,
        sso.client("198.51.100.22") as second,
    ):
        starts = []
        for http in (first, second):
            started = await http.post(
                f"/api/auth/oidc/{SLUG}/link",
                json={"current_password": PASSWORD},
                headers=user,
            )
            assert started.status_code == 200, started.text
            starts.append(started.json()["authorize_url"])
        done = await first.get(sso.idp.authorize(starts[0], subject="a"))
        assert landing(done) == ("/settings/account", {"sso_link": "linked"})
        late = await second.get(sso.idp.authorize(starts[1], subject="b"))
        assert landing(late) == ("/settings/account", {"sso_link": "already_linked"})
    async with sso.sessions() as db:
        assert [
            i.subject for i in (await db.execute(select(OidcIdentity))).scalars()
        ] == ["a"]


@pytest.mark.parametrize(
    "path",
    (
        f"/api/auth/oidc/{SLUG}/link",
        "/api/auth/identities/00000000-0000-7000-8000-000000000000/unlink",
        "/api/auth/password/remove",
    ),
)
async def test_a_password_check_from_a_foreign_origin_is_the_published_refusal(
    tmp_path, path
):
    # The three routes that check a password answer a foreign origin with
    # the coded 403, and their OpenAPI operations say so.
    sso, admin = await _ready(tmp_path)
    async with sso.client() as http:
        refused = await http.post(
            path,
            json={"current_password": PASSWORD},
            headers={**admin, "Origin": "https://elsewhere.test"},
        )

    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "origin_not_allowed"
    assert refused.json()["detail"]["params"]["expected_origin"] == "https://spa.test"
    template = path.replace(
        "00000000-0000-7000-8000-000000000000", "{identity_id}"
    ).replace(f"/oidc/{SLUG}/", "/oidc/{slug}/")
    responses = sso.app.openapi()["paths"][template]["post"]["responses"]
    detail = responses["403"]["content"]["application/json"]["schema"]["properties"][
        "detail"
    ]
    shapes = detail.get("anyOf", [detail])
    codes = {
        code
        for shape in shapes
        for code in shape.get("properties", {}).get("code", {}).get("enum", [])
    }
    assert "origin_not_allowed" in codes
    assert {"type": "string"} in shapes, "a missing Origin's plain refusal"
    assert "429" in responses
