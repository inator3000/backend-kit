"""The provider's groups decide who may sign in and who is an admin.

``OIDC_ALLOWED_GROUPS`` refuses a single sign-on outside them, and one
whose token has no groups claim. ``OIDC_ADMIN_GROUPS`` makes the admin
role of an account signing in with single sign-on mirror the groups, with
no exception; a token without the groups claim changes no role. A password
sign-in never changes a role. Every change is logged as a warning. Unset,
nothing changes.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from inator_backend_kit.oidc import create_oidc_routers

from _oidc_deploy import (
    PASSWORD,
    bearer,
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
    """The bootstrap admin ``jordan`` (password) and ``kuroko``, a member who
    linked ``kuroko-sub`` while in ``inator-users``."""

    sso = await deploy(tmp_path, **options)
    async with sso.client() as http:
        admin = await first_admin(http)
    kuroko = await invited(sso, admin, "kuroko")
    async with sso.client() as http:
        linked = await link(http, kuroko, sso.idp, subject="kuroko-sub", groups=["inator-users"])
        assert landing(linked) == ("/settings/account", {"sso_link": "linked"})
    return sso, admin


async def _sign_in(sso, subject="kuroko-sub", **identity):
    """(where the callback sent the browser, who it signed in or None)."""

    async with sso.client() as browser:
        done = await sso_round_trip(browser, sso.idp, subject=subject, **identity)
        return landing(done), await refreshed_user(browser)


async def _password_sign_in(sso, username: str):
    async with sso.client() as http:
        login = await http.post("/api/auth/login", json={"username": username, "password": PASSWORD})
        assert login.status_code == 200, login.text
        return bearer(login)


async def _set_admin(sso, admin, username: str, is_admin: bool) -> None:
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
        target = next(u for u in users if u["username"] == username)
        changed = await http.patch(
            f"/api/admin/users/{target['id']}", json={"is_admin": is_admin}, headers=admin
        )
        assert changed.status_code == 200, changed.text


async def _is_admin(sso, admin, username: str) -> bool:
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
    return next(u for u in users if u["username"] == username)["is_admin"]


# Who may sign in


async def test_a_member_of_an_allowed_group_signs_in(tmp_path):
    sso, _ = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    (path, _), me = await _sign_in(sso, groups=["family", "inator-users"])
    assert path == "/"
    assert me["username"] == "kuroko"


@pytest.mark.parametrize("groups", [["family"], []])
async def test_anyone_outside_the_allowed_groups_is_refused_with_its_own_code(tmp_path, groups):
    sso, _ = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    landed, me = await _sign_in(sso, groups=groups)
    assert landed == ("/login", {"sso_error": "not_allowed"})
    assert me is None


async def test_a_token_without_the_groups_claim_is_refused_rather_than_let_in(tmp_path):
    sso, _ = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    landed, me = await _sign_in(sso, groups=None)
    assert landed == ("/login", {"sso_error": "groups_missing"})
    assert me is None


async def test_the_admin_groups_do_not_widen_the_allowed_groups(tmp_path):
    sso, _ = await _ready(
        tmp_path,
        allowed_groups=frozenset({"inator-users"}),
        admin_groups=frozenset({"inator-admins"}),
    )
    landed, me = await _sign_in(sso, groups=["inator-admins"])
    assert landed == ("/login", {"sso_error": "not_allowed"})
    assert me is None
    (path, _), me = await _sign_in(sso, groups=["inator-admins", "inator-users"])
    assert (path, me["is_admin"]) == ("/", True)


async def test_without_allowed_groups_anyone_the_provider_lets_through_signs_in(tmp_path):
    sso, _ = await _ready(tmp_path)
    (path, _), me = await _sign_in(sso, groups=None)
    assert path == "/"
    assert me["username"] == "kuroko"


async def test_an_outsider_gets_no_account_made(tmp_path):
    sso, admin = await _ready(
        tmp_path, registration=True, allowed_groups=frozenset({"inator-users"})
    )
    landed, _ = await _sign_in(sso, subject="stranger", preferred_username="stranger", groups=[])
    assert landed == ("/login", {"sso_error": "not_allowed"})
    landed, _ = await _sign_in(sso, subject="stranger", preferred_username="stranger")
    assert landed == ("/login", {"sso_error": "groups_missing"})
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
    assert sorted(u["username"] for u in users) == ["jordan", "kuroko"]


async def test_an_outsider_cannot_be_linked(tmp_path):
    sso, admin = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    async with sso.client() as http:
        done = await link(http, admin, sso.idp, subject="jordan-sub", groups=["family"])
    assert landing(done) == ("/settings/account", {"sso_link": "not_allowed"})
    async with sso.client() as http:
        done = await link(http, admin, sso.idp, subject="jordan-sub")
    assert landing(done) == ("/settings/account", {"sso_link": "groups_missing"})


# Who is an admin


async def test_a_member_of_an_admin_group_becomes_an_admin(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    _, me = await _sign_in(sso, groups=["inator-admins"])
    assert me["is_admin"] is True


async def test_the_role_follows_the_groups_at_each_sign_in(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is False
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    assert (await _sign_in(sso, groups=[]))[1]["is_admin"] is False


async def test_an_admin_made_another_way_loses_the_role_at_a_sign_in_outside_the_groups(tmp_path):
    sso, admin = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    await _set_admin(sso, admin, "kuroko", True)
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is False


async def test_the_last_admin_loses_the_role_too(tmp_path):
    sso, jordan = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    kuroko = await _password_sign_in(sso, "kuroko")
    # kuroko, an admin by the groups, takes jordan's role: kuroko is the last admin.
    await _set_admin(sso, kuroko, "jordan", False)
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is False


async def test_a_password_sign_in_changes_no_role(tmp_path):
    sso, jordan = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    # The bootstrap admin links an identity outside the groups but signs in
    # with the password: still an admin.
    async with sso.client() as http:
        done = await link(http, jordan, sso.idp, subject="jordan-sub", groups=["family"])
        assert landing(done) == ("/settings/account", {"sso_link": "linked"})
    again = await _password_sign_in(sso, "jordan")
    assert await _is_admin(sso, again, "jordan") is True
    # Neither does kuroko's sign-in with single sign-on touch jordan.
    await _sign_in(sso, groups=["inator-admins"])
    assert await _is_admin(sso, again, "jordan") is True


async def test_a_token_without_the_groups_claim_changes_no_role(tmp_path, caplog):
    sso, jordan = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    with caplog.at_level(logging.WARNING):
        (path, _), me = await _sign_in(sso, groups=None)
    assert (path, me["is_admin"]) == ("/", True)
    assert any(
        r.levelno == logging.WARNING and "groups" in r.getMessage() and "kuroko" in r.getMessage()
        for r in caplog.records
    )
    await _set_admin(sso, jordan, "kuroko", False)
    assert (await _sign_in(sso, groups=None))[1]["is_admin"] is False


async def test_each_role_change_is_logged_as_a_warning_with_the_groups_seen(tmp_path, caplog):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    with caplog.at_level(logging.WARNING):
        await _sign_in(sso, groups=["inator-admins", "family"])
        await _sign_in(sso, groups=["family"])
    changes = [
        r.getMessage() for r in caplog.records
        if r.levelno == logging.WARNING and "kuroko" in r.getMessage()
    ]
    assert len(changes) == 2
    assert "inator-admins" in changes[0] and "family" in changes[0]
    assert "family" in changes[1]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await _sign_in(sso, groups=["family"])
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_losing_the_role_revokes_the_invites_made_as_an_admin(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    await _sign_in(sso, groups=["inator-admins"])
    async with sso.client() as http:
        made = await http.post("/api/invites", json={}, headers=await _password_sign_in(sso, "kuroko"))
        assert made.status_code == 200, made.text
    await _sign_in(sso, groups=[])
    async with sso.client("203.0.113.88") as stranger:
        used = await stranger.post(
            "/api/auth/register",
            json={"username": "uiharu", "password": PASSWORD, "invite_code": made.json()["code"]},
        )
    assert used.status_code != 200


async def test_an_account_made_by_single_sign_on_in_an_admin_group_is_an_admin(tmp_path):
    sso, _ = await _ready(tmp_path, registration=True, admin_groups=frozenset({"inator-admins"}))
    _, me = await _sign_in(sso, subject="new-sub", preferred_username="saten", groups=["inator-admins"])
    assert (me["username"], me["is_admin"]) == ("saten", True)


async def test_without_admin_groups_the_groups_change_no_role(tmp_path):
    sso, jordan = await _ready(tmp_path)
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is False
    await _set_admin(sso, jordan, "kuroko", True)
    assert (await _sign_in(sso, groups=[]))[1]["is_admin"] is True


async def test_the_groups_claim_can_have_another_name(tmp_path):
    sso, _ = await _ready(
        tmp_path, admin_groups=frozenset({"inator-admins"}), groups_claim="roles"
    )
    _, me = await _sign_in(sso, groups=["inator-admins"], groups_claim="roles")
    assert me["is_admin"] is True
    # Only the configured claim counts: under another name it is missing.
    _, me = await _sign_in(sso, groups=["family"], groups_claim="groups")
    assert me["is_admin"] is True
    _, me = await _sign_in(sso, groups=["family"], groups_claim="roles")
    assert me["is_admin"] is False


async def test_admin_groups_need_no_extra_column(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True


async def test_an_admin_removed_from_every_group_is_refused_and_no_longer_an_admin(tmp_path):
    sso, _ = await _ready(
        tmp_path,
        allowed_groups=frozenset({"inator-users"}),
        admin_groups=frozenset({"inator-admins"}),
    )
    (path, _), me = await _sign_in(sso, groups=["inator-users", "inator-admins"])
    assert (path, me["is_admin"]) == ("/", True)
    landed, me = await _sign_in(sso, groups=[])
    assert (landed, me) == (("/login", {"sso_error": "not_allowed"}), None)
    # The password still signs in, as a member only.
    kuroko = await _password_sign_in(sso, "kuroko")
    async with sso.client() as http:
        assert (await http.get("/api/admin/users", headers=kuroko)).status_code == 403


async def test_a_refused_sign_in_never_makes_an_admin(tmp_path):
    sso, jordan = await _ready(
        tmp_path,
        allowed_groups=frozenset({"inator-users"}),
        admin_groups=frozenset({"inator-admins"}),
    )
    landed, _ = await _sign_in(sso, groups=["inator-admins"])
    assert landed == ("/login", {"sso_error": "not_allowed"})
    assert await _is_admin(sso, jordan, "kuroko") is False


@pytest.mark.parametrize("groups", [[{"name": "inator-admins"}], [""]])
async def test_a_list_with_no_group_names_counts_as_a_missing_claim(tmp_path, groups):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    (path, _), me = await _sign_in(sso, groups=groups)
    assert (path, me["is_admin"]) == ("/", True)
    (tmp_path / "allowed").mkdir()
    allowed, _ = await _ready(tmp_path / "allowed", allowed_groups=frozenset({"inator-users"}))
    landed, _ = await _sign_in(allowed, groups=groups)
    assert landed == ("/login", {"sso_error": "groups_missing"})


async def test_one_group_name_alone_counts_as_a_list_of_one(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups="inator-admins"))[1]["is_admin"] is True


async def test_while_everyone_may_invite_a_demotion_keeps_the_invites(tmp_path):
    sso, jordan = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    async with sso.client() as http:
        switched = await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=jordan
        )
        assert switched.status_code == 200, switched.text
    await _sign_in(sso, groups=["inator-admins"])
    async with sso.client() as http:
        made = await http.post("/api/invites", json={}, headers=await _password_sign_in(sso, "kuroko"))
        assert made.status_code == 200, made.text
    assert (await _sign_in(sso, groups=[]))[1]["is_admin"] is False
    async with sso.client("203.0.113.88") as stranger:
        used = await stranger.post(
            "/api/auth/register",
            json={"username": "uiharu", "password": PASSWORD, "invite_code": made.json()["code"]},
        )
    assert used.status_code == 200, used.text


async def test_admin_groups_with_a_user_model_without_the_admin_role_stop_startup(tmp_path):
    sso = await deploy(tmp_path)

    class Account:  # an application's user table with no admin role
        id = None

    auth = SimpleNamespace(
        browser_session=SimpleNamespace(session_model=object, public_origin="https://app.example"),
        user_model=Account,
    )
    oidc = replace(sso.oidc, admin_groups=frozenset({"inator-admins"}))
    with pytest.raises(ValueError, match="OIDC_ADMIN_GROUPS needs an is_admin column on Account"):
        create_oidc_routers(oidc, auth)
