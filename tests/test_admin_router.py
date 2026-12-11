"""The admin API: who may use it, what it guarantees, and what settings do."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from inator_backend_kit import UserDeletionRefused

from _admin_deploy import (
    PASSWORD,
    Deployment,
    UserAvatar,
    bearer,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    register,
    running,
    sqlite_url,
)


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed):
            yield deployed
    finally:
        await deployed.engine.dispose()


async def user_id(deployment: Deployment, admin: dict[str, str], username: str) -> str:
    async with client(deployment.app) as http:
        users = (await http.get("/api/admin/users", headers=admin)).json()
    return next(user["id"] for user in users if user["username"] == username)


async def token_probe(deployment: Deployment, token: str) -> int:
    """What a route behind the API-token dependency answers this token."""

    async def whoami(user: Any = Depends(deployment.token_auth)) -> dict:
        return {"username": user.username}

    probe = FastAPI()
    probe.add_api_route("/whoami", whoami)
    async with AsyncClient(
        transport=ASGITransport(app=probe), base_url="https://api.test"
    ) as http:
        return (await http.get("/whoami", headers={"X-API-Token": token})).status_code


@pytest.mark.asyncio
async def test_every_admin_route_answers_403_to_a_user(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        jordan_id = await user_id(deployment, admin, "jordan")
        calls: list[tuple[str, str, Any]] = [
            ("GET", "/api/admin/users", None),
            ("POST", f"/api/admin/users/{jordan_id}/disable", None),
            ("POST", f"/api/admin/users/{jordan_id}/enable", None),
            ("POST", f"/api/admin/users/{jordan_id}/password-reset", None),
            ("PATCH", f"/api/admin/users/{jordan_id}", {"is_admin": False}),
            ("DELETE", f"/api/admin/users/{jordan_id}", None),
            ("GET", "/api/admin/settings", None),
            ("PATCH", "/api/admin/settings", {"registration_mode": "open"}),
        ]
        for method, path, body in calls:
            response = await http.request(method, path, json=body, headers=sam)
            assert response.status_code == 403, (method, path, response.text)
            assert response.json()["detail"]["code"] == "admin_required"
        anonymous = await http.get("/api/admin/users")
        me = await http.get("/api/auth/me", headers=admin)

    assert anonymous.status_code == 401
    assert me.json()["is_admin"] is True


@pytest.mark.asyncio
async def test_the_last_admin_cannot_be_removed_by_anyone(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        jordan = await first_admin(http)
        jordan_id = await user_id(deployment, jordan, "jordan")
        self_demotion = await http.patch(
            f"/api/admin/users/{jordan_id}", json={"is_admin": False}, headers=jordan
        )
        await invited_user(deployment, jordan, "sam")
        sam_id = await user_id(deployment, jordan, "sam")
        promoted = await http.patch(
            f"/api/admin/users/{sam_id}", json={"is_admin": True}, headers=jordan
        )
        # Two admins: one takes the other's role, and then is the last.
        async with client(deployment.app, "203.0.113.50") as sam_client:
            sam = bearer(await login(sam_client, "sam"))
            stepped_down = await sam_client.patch(
                f"/api/admin/users/{jordan_id}", json={"is_admin": False}, headers=sam
            )
            last = await sam_client.patch(
                f"/api/admin/users/{sam_id}", json={"is_admin": False}, headers=sam
            )
        users = (await http.get("/api/admin/users", headers=sam)).json()

    # The only admin's own role: refused as their own, before it would be the last.
    assert self_demotion.status_code == 409
    assert self_demotion.json()["detail"]["code"] == "own_account"
    assert promoted.status_code == 200 and promoted.json()["is_admin"] is True
    assert stepped_down.status_code == 200, stepped_down.text
    assert last.status_code == 409
    assert {user["username"]: user["is_admin"] for user in users} == {
        "jordan": False,
        "sam": True,
    }


@pytest.mark.asyncio
async def test_a_disabled_user_cannot_sign_in_and_their_credentials_die(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        async with client(deployment.app, "203.0.113.60") as sam_client:
            code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
            sam = bearer(await register(sam_client, "sam", code))
            token = (
                await sam_client.post(
                    "/api/tokens",
                    json={"name": "cli", "current_password": PASSWORD},
                    headers=sam,
                )
            ).json()["plaintext"]
            sam_id = await user_id(deployment, admin, "sam")
            token_before = await token_probe(deployment, token)

            disabled = await http.post(f"/api/admin/users/{sam_id}/disable", headers=admin)
            access = await sam_client.get("/api/auth/me", headers=sam)
            refresh = await sam_client.post("/api/auth/refresh")
            signed_in = await login(sam_client, "sam")
            wrong_password = await login(sam_client, "sam", "not the password")
            listed = (await http.get("/api/admin/users", headers=admin)).json()
            token_after = await token_probe(deployment, token)

            enabled = await http.post(f"/api/admin/users/{sam_id}/enable", headers=admin)
            back = await login(sam_client, "sam")

    assert disabled.status_code == 200 and disabled.json()["disabled"] is True
    assert access.status_code == 401
    assert refresh.status_code == 401
    assert signed_in.status_code == 403
    assert signed_in.json()["detail"]["code"] == "account_disabled"
    # Without the password nobody learns the account is disabled.
    assert wrong_password.status_code == 401
    assert next(user for user in listed if user["username"] == "sam")["disabled"] is True
    assert (token_before, token_after) == (200, 401)
    assert enabled.status_code == 200
    assert back.status_code == 200


@pytest.mark.asyncio
async def test_an_admin_cannot_disable_themselves(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        jordan_id = await user_id(deployment, admin, "jordan")
        response = await http.post(f"/api/admin/users/{jordan_id}/disable", headers=admin)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "own_account"


@pytest.mark.asyncio
async def test_an_admin_gets_a_reset_code_for_others_but_not_for_themselves(
    deployment: Deployment,
) -> None:
    """A reset code for one's own account would sign one out everywhere and
    lean on a code that may get lost before it is used: an admin changes
    their own password under Account. For anyone else a code is issued."""

    async with client(deployment.app) as http:
        admin = await first_admin(http)
        await invited_user(deployment, admin, "sam")
        jordan_id = await user_id(deployment, admin, "jordan")
        sam_id = await user_id(deployment, admin, "sam")
        own = await http.post(f"/api/admin/users/{jordan_id}/password-reset", headers=admin)
        others = await http.post(f"/api/admin/users/{sam_id}/password-reset", headers=admin)
        still_signed_in = await http.get("/api/auth/me", headers=admin)
        own_password = await login(http, "jordan")

    assert own.status_code == 409, own.text
    assert own.json()["detail"]["code"] == "own_password_reset"
    assert "Account" in own.json()["detail"]["message"]
    assert "Change password" in own.json()["detail"]["message"]
    assert others.status_code == 200, others.text
    assert others.json()["code"]
    assert still_signed_in.status_code == 200
    assert own_password.status_code == 200


@pytest.mark.asyncio
async def test_a_reset_code_leaves_the_current_password_working_until_it_is_used(
    deployment: Deployment,
) -> None:
    """Issuing a code changes nothing yet: a code that is never used, or
    lost, leaves the account as it was."""

    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        sam_id = await user_id(deployment, admin, "sam")
        issued = await http.post(f"/api/admin/users/{sam_id}/password-reset", headers=admin)
        session = await http.get("/api/auth/me", headers=sam)
        password = await login(http, "sam")

    assert issued.status_code == 200
    assert session.status_code == 200
    assert password.status_code == 200


@pytest.mark.asyncio
async def test_a_reset_code_sets_a_new_password_once(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        sam_id = await user_id(deployment, admin, "sam")
        issued = await http.post(f"/api/admin/users/{sam_id}/password-reset", headers=admin)
        code = issued.json()["code"]
        reset = await http.post(
            "/api/auth/password-reset",
            json={"code": code, "new_password": "a brand new password"},
        )
        reused = await http.post(
            "/api/auth/password-reset",
            json={"code": code, "new_password": "yet another password"},
        )
        old_session = await http.get("/api/auth/me", headers=sam)
        old_password = await login(http, "sam")
        new_password = await login(http, "sam", "a brand new password")

    assert issued.status_code == 200
    assert reset.status_code == 204, reset.text
    assert reused.status_code == 400
    assert reused.json()["detail"]["code"] == "password_reset_invalid"
    assert old_session.status_code == 401
    assert old_password.status_code == 401
    assert new_password.status_code == 200


@pytest.mark.asyncio
async def test_deletion_follows_the_application_policy(tmp_path: Path) -> None:
    async def keep_sam(user: Any, _db: Any) -> None:
        if user.username == "sam":
            raise UserDeletionRefused("sam still owns a workspace with things in it")

    deployed = await deploy(sqlite_url(tmp_path), delete_user_fn=keep_sam)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            await invited_user(deployed, admin, "sam")
            await invited_user(deployed, admin, "shinji")
            sam_id = await user_id(deployed, admin, "sam")
            shinji_id = await user_id(deployed, admin, "shinji")
            refused = await http.delete(f"/api/admin/users/{sam_id}", headers=admin)
            deleted = await http.delete(f"/api/admin/users/{shinji_id}", headers=admin)
            names = [u["username"] for u in (await http.get("/api/admin/users", headers=admin)).json()]
    finally:
        await deployed.engine.dispose()

    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "code": "user_deletion_refused",
        "message": "sam still owns a workspace with things in it",
    }
    assert deleted.status_code == 204
    assert names == ["jordan", "sam"]


@pytest.mark.asyncio
async def test_without_a_policy_no_account_is_deleted(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        await invited_user(deployment, admin, "sam")
        sam_id = await user_id(deployment, admin, "sam")
        response = await http.delete(f"/api/admin/users/{sam_id}", headers=admin)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "user_deletion_unavailable"


@pytest.mark.asyncio
async def test_closed_registration_admits_nobody(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
        changed = await http.patch(
            "/api/admin/settings", json={"registration_mode": "closed"}, headers=admin
        )
        async with client(deployment.app, "203.0.113.70") as guest:
            refused = await register(guest, "sam", code)
            mode = (await guest.get("/api/auth/registration")).json()["mode"]

    assert changed.json()["registration_mode"] == "closed"
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "registration_closed"
    assert mode == "closed"


@pytest.mark.asyncio
async def test_open_registration_needs_no_invite(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        await http.patch(
            "/api/admin/settings", json={"registration_mode": "open"}, headers=admin
        )
        async with client(deployment.app, "203.0.113.71") as guest:
            joined = await register(guest, "sam")
            me = await guest.get("/api/auth/me", headers=bearer(joined))

    assert joined.status_code == 200, joined.text
    assert me.json()["is_admin"] is False


@pytest.mark.asyncio
async def test_invite_mode_still_demands_a_code(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        await first_admin(http)
        async with client(deployment.app, "203.0.113.72") as guest:
            refused = await register(guest, "sam")

    assert refused.status_code == 400
    assert refused.json()["detail"]["code"] == "invite_code_invalid"


@pytest.mark.asyncio
async def test_only_admins_create_invites_when_the_setting_says_so(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=admin
        )
        before = await http.post("/api/invites", json={}, headers=sam)
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "admins"}, headers=admin
        )
        after = await http.post("/api/invites", json={}, headers=sam)
        sam_view = (await http.get("/api/invites/settings", headers=sam)).json()
        admin_still = await http.post("/api/invites", json={}, headers=admin)

    assert before.status_code == 200
    assert after.status_code == 403
    assert sam_view["can_create"] is False
    assert admin_still.status_code == 200


@pytest.mark.asyncio
async def test_by_default_only_admins_create_invites_and_a_stored_all_stays(
    deployment: Deployment,
) -> None:
    # An instance whose admin never chose lets admins alone
    # make invites; one that chose "Everyone" keeps that choice.
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        shown = (await http.get("/api/admin/settings", headers=admin)).json()
        refused = await http.post("/api/invites", json={}, headers=sam)
        sam_view = (await http.get("/api/invites/settings", headers=sam)).json()
        admin_may = await http.post("/api/invites", json={}, headers=admin)
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=admin
        )
        await http.patch(
            "/api/admin/settings", json={"registration_mode": "invite"}, headers=admin
        )
        kept = (await http.get("/api/admin/settings", headers=admin)).json()
        allowed = await http.post("/api/invites", json={}, headers=sam)

    assert shown["invite_creators"] == "admins"
    assert refused.status_code == 403
    assert sam_view["can_create"] is False
    assert admin_may.status_code == 200
    assert kept["invite_creators"] == "all"
    assert allowed.status_code == 200


def _days_left(created: dict[str, Any]) -> Any:
    from datetime import datetime, timezone

    expires = datetime.fromisoformat(created["expires"])
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires - datetime.now(timezone.utc)


# The invite lifetime is INVITE_TTL_DAYS only: neither settings answer names
# one, and a PATCH that sends one is refused as an unknown field.
@pytest.mark.asyncio
async def test_the_settings_name_no_invite_lifetime(deployment: Deployment) -> None:
    from datetime import timedelta

    async with client(deployment.app) as http:
        admin = await first_admin(http)
        shown = (await http.get("/api/admin/settings", headers=admin)).json()
        refused = await http.patch(
            "/api/admin/settings",
            json={"invite_default_expires_in": "1d"},
            headers=admin,
        )
        view = (await http.get("/api/invites/settings", headers=admin)).json()
        created = (await http.post("/api/invites", json={}, headers=admin)).json()

    assert shown == {"registration_mode": "invite", "invite_creators": "admins"}
    assert refused.status_code == 422
    assert view == {"can_create": True}
    assert timedelta(days=6, hours=23) < _days_left(created) <= timedelta(days=7)


@pytest.mark.asyncio
async def test_invite_ttl_days_sets_an_invites_lifetime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    monkeypatch.setenv("INVITE_TTL_DAYS", "90")
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            created = (await http.post("/api/invites", json={}, headers=admin)).json()
    finally:
        await deployed.engine.dispose()

    assert timedelta(days=89, hours=23) < _days_left(created) <= timedelta(days=90)


@pytest.mark.asyncio
async def test_an_invite_ttl_days_out_of_range_stops_the_server_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVITE_TTL_DAYS", "0")
    with pytest.raises(RuntimeError, match=r"^INVITE_TTL_DAYS must be at least 1, got 0$"):
        await deploy(sqlite_url(tmp_path))


def test_the_published_schema_names_no_invite_lifetime(deployment: Deployment) -> None:
    schemas = deployment.app.openapi()["components"]["schemas"]
    lifetime = {"expiresIn", "expires_in", "default_expires_in", "max_expires_in",
                "invite_default_expires_in", "invite_max_expires_in"}

    for model in ("AdminSettingsOut", "AdminSettingsPatch", "InviteSettingsOut", "_GenerateInviteIn"):
        assert not lifetime & set(schemas[model]["properties"]), model


# Each account row says where its picture is, as /auth/me and a workspace's
# members do, so the admin's Users page shows the same faces: with the
# application's avatars table (``avatar_model``) a row with a picture has
# its URL, one without has null; without the table every row has null.
@pytest.mark.asyncio
async def test_account_rows_carry_their_avatar_url_with_the_avatars_table(tmp_path: Path) -> None:
    from uuid import UUID

    from inator_backend_kit.avatars import avatar_url

    deployed = await deploy(sqlite_url(tmp_path), avatar_model=UserAvatar)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            await invited_user(deployed, admin, "sam")
            sam_id = await user_id(deployed, admin, "sam")
            digest = "ab" * 32
            async with deployed.sessions() as session:
                session.add(UserAvatar(user_id=UUID(sam_id), image=b"webp", sha256=digest))
                await session.commit()

            rows = {row["username"]: row for row in (await http.get("/api/admin/users", headers=admin)).json()}
            changed = await http.patch(f"/api/admin/users/{sam_id}", json={"is_admin": True}, headers=admin)
    finally:
        await deployed.engine.dispose()

    assert rows["sam"]["avatar"] == avatar_url(sam_id, digest)
    assert rows["jordan"]["avatar"] is None
    assert changed.status_code == 200, changed.text
    assert changed.json()["avatar"] == avatar_url(sam_id, digest), "a changed row keeps its picture"


@pytest.mark.asyncio
async def test_account_rows_have_a_null_avatar_without_the_avatars_table(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        users = (await http.get("/api/admin/users", headers=admin)).json()
    assert [user["avatar"] for user in users] == [None]


@pytest.mark.asyncio
async def test_account_rows_take_the_avatar_routes_prefix(tmp_path: Path) -> None:
    from uuid import UUID

    from inator_backend_kit.avatars import avatar_url

    deployed = await deploy(sqlite_url(tmp_path), avatar_model=UserAvatar, avatar_prefix="/v2")
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            jordan_id = await user_id(deployed, admin, "jordan")
            digest = "cd" * 32
            async with deployed.sessions() as session:
                session.add(UserAvatar(user_id=UUID(jordan_id), image=b"webp", sha256=digest))
                await session.commit()
            users = (await http.get("/api/admin/users", headers=admin)).json()
    finally:
        await deployed.engine.dispose()

    assert [user["avatar"] for user in users] == [avatar_url(jordan_id, digest, prefix="/v2")]

