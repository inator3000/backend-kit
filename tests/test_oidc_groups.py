"""The provider's groups decide who may sign in and who is an admin.

``OIDC_ALLOWED_GROUPS`` refuses a single sign-on outside them;
``OIDC_ADMIN_GROUPS`` makes members admins at each sign-in and takes the
role from a non-member whose role the groups gave, never from the last
admin nor from an admin made any other way. Unset, nothing changes.
"""

from __future__ import annotations

import pytest

from _oidc_deploy import (
    PASSWORD,
    RolesOidcIdentity,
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
    """The bootstrap admin ``misaka`` (password) and ``kuroko``, a member who
    linked ``kuroko-sub`` while in ``inator-users``."""

    options.setdefault("identity_model", RolesOidcIdentity)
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


async def _set_admin(sso, admin, username: str, is_admin: bool) -> None:
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
        target = next(u for u in users if u["username"] == username)
        changed = await http.patch(
            f"/api/admin/users/{target['id']}", json={"is_admin": is_admin}, headers=admin
        )
        assert changed.status_code == 200, changed.text


# Who may sign in


async def test_a_member_of_an_allowed_group_signs_in(tmp_path):
    sso, _ = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    (path, _), me = await _sign_in(sso, groups=["family", "inator-users"])
    assert path == "/"
    assert me["username"] == "kuroko"


@pytest.mark.parametrize("groups", [["family"], [], None])
async def test_anyone_outside_the_allowed_groups_is_refused_with_its_own_code(tmp_path, groups):
    sso, _ = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    landed, me = await _sign_in(sso, groups=groups)
    assert landed == ("/login", {"sso_error": "not_allowed"})
    assert me is None


async def test_a_member_of_the_admin_groups_counts_as_allowed(tmp_path):
    sso, _ = await _ready(
        tmp_path,
        allowed_groups=frozenset({"inator-users"}),
        admin_groups=frozenset({"inator-admins"}),
    )
    (path, _), me = await _sign_in(sso, groups=["inator-admins"])
    assert path == "/"
    assert me["is_admin"] is True


async def test_without_allowed_groups_anyone_the_provider_lets_through_signs_in(tmp_path):
    sso, _ = await _ready(tmp_path)
    (path, _), me = await _sign_in(sso, groups=None)
    assert path == "/"
    assert me["username"] == "kuroko"


async def test_an_outsider_gets_no_account_made(tmp_path):
    sso, admin = await _ready(
        tmp_path, registration=True, allowed_groups=frozenset({"inator-users"})
    )
    landed, me = await _sign_in(sso, subject="stranger", preferred_username="stranger")
    assert landed == ("/login", {"sso_error": "not_allowed"})
    async with sso.client() as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
    assert sorted(u["username"] for u in users) == ["kuroko", "misaka"]


async def test_an_outsider_cannot_be_linked(tmp_path):
    sso, admin = await _ready(tmp_path, allowed_groups=frozenset({"inator-users"}))
    async with sso.client() as http:
        done = await link(http, admin, sso.idp, subject="misaka-sub", groups=["family"])
    assert landing(done) == ("/settings/account", {"sso_link": "not_allowed"})


# Who is an admin


async def test_a_member_of_an_admin_group_becomes_an_admin(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    _, me = await _sign_in(sso, groups=["inator-admins"])
    assert me["is_admin"] is True


async def test_leaving_the_admin_groups_takes_the_role_they_gave(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is False
    # And back again.
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True


async def test_an_admin_made_another_way_keeps_the_role_outside_the_groups(tmp_path):
    sso, admin = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    await _set_admin(sso, admin, "kuroko", True)
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is True
    # The bootstrap admin, signing in with single sign-on outside the groups.
    async with sso.client() as http:
        assert (await link(http, admin, sso.idp, subject="misaka-sub")).status_code == 303
    assert (await _sign_in(sso, subject="misaka-sub", groups=[]))[1]["is_admin"] is True


async def test_the_last_admin_keeps_the_role_until_another_admin_exists(tmp_path):
    sso, misaka = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is True
    async with sso.client() as http:
        login = await http.post("/api/auth/login", json={"username": "kuroko", "password": PASSWORD})
        kuroko = bearer(login)
    # kuroko, an admin by the groups, takes misaka's role: kuroko is the last admin.
    await _set_admin(sso, kuroko, "misaka", False)
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is True
    # Once another admin exists, the next sign-in outside the groups takes it.
    await _set_admin(sso, kuroko, "misaka", True)
    assert (await _sign_in(sso, groups=["family"]))[1]["is_admin"] is False


async def test_losing_the_role_revokes_the_invites_made_as_an_admin(tmp_path):
    sso, _ = await _ready(tmp_path, admin_groups=frozenset({"inator-admins"}))
    await _sign_in(sso, groups=["inator-admins"])
    async with sso.client() as http:
        login = await http.post("/api/auth/login", json={"username": "kuroko", "password": PASSWORD})
        made = await http.post("/api/invites", json={}, headers=bearer(login))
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
    sso, _ = await _ready(tmp_path)
    assert (await _sign_in(sso, groups=["inator-admins"]))[1]["is_admin"] is False


async def test_the_groups_claim_can_have_another_name(tmp_path):
    sso, _ = await _ready(
        tmp_path, admin_groups=frozenset({"inator-admins"}), groups_claim="roles"
    )
    _, me = await _sign_in(sso, groups=["inator-admins"], groups_claim="roles")
    assert me["is_admin"] is True
    _, me = await _sign_in(sso, groups=["inator-admins"], groups_claim="groups")
    assert me["is_admin"] is False


async def test_admin_groups_without_the_roles_column_stop_startup(tmp_path):
    with pytest.raises(ValueError, match="OidcIdentityRolesMixin"):
        await deploy(tmp_path, admin_groups=frozenset({"inator-admins"}))
