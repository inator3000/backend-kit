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
        rei = await invited_user(deployment, admin, "rei")
        misaka_id = await user_id(deployment, admin, "misaka")
        calls: list[tuple[str, str, Any]] = [
            ("GET", "/api/admin/users", None),
            ("POST", f"/api/admin/users/{misaka_id}/disable", None),
            ("POST", f"/api/admin/users/{misaka_id}/enable", None),
            ("POST", f"/api/admin/users/{misaka_id}/password-reset", None),
            ("PATCH", f"/api/admin/users/{misaka_id}", {"is_admin": False}),
            ("DELETE", f"/api/admin/users/{misaka_id}", None),
            ("GET", "/api/admin/settings", None),
            ("PATCH", "/api/admin/settings", {"registration_mode": "open"}),
        ]
        for method, path, body in calls:
            response = await http.request(method, path, json=body, headers=rei)
            assert response.status_code == 403, (method, path, response.text)
            assert response.json()["detail"]["code"] == "admin_required"
        anonymous = await http.get("/api/admin/users")
        me = await http.get("/api/auth/me", headers=admin)

    assert anonymous.status_code == 401
    assert me.json()["is_admin"] is True


@pytest.mark.asyncio
async def test_the_last_admin_cannot_be_removed_by_anyone(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        misaka = await first_admin(http)
        misaka_id = await user_id(deployment, misaka, "misaka")
        self_demotion = await http.patch(
            f"/api/admin/users/{misaka_id}", json={"is_admin": False}, headers=misaka
        )
        await invited_user(deployment, misaka, "rei")
        rei_id = await user_id(deployment, misaka, "rei")
        promoted = await http.patch(
            f"/api/admin/users/{rei_id}", json={"is_admin": True}, headers=misaka
        )
        # Two admins: one takes the other's role, and then is the last.
        async with client(deployment.app, "203.0.113.50") as rei_client:
            rei = bearer(await login(rei_client, "rei"))
            stepped_down = await rei_client.patch(
                f"/api/admin/users/{misaka_id}", json={"is_admin": False}, headers=rei
            )
            last = await rei_client.patch(
                f"/api/admin/users/{rei_id}", json={"is_admin": False}, headers=rei
            )
        users = (await http.get("/api/admin/users", headers=rei)).json()

    # The only admin's own role: refused as their own, before it would be the last.
    assert self_demotion.status_code == 409
    assert self_demotion.json()["detail"]["code"] == "own_account"
    assert promoted.status_code == 200 and promoted.json()["is_admin"] is True
    assert stepped_down.status_code == 200, stepped_down.text
    assert last.status_code == 409
    assert {user["username"]: user["is_admin"] for user in users} == {
        "misaka": False,
        "rei": True,
    }


@pytest.mark.asyncio
async def test_a_disabled_user_cannot_sign_in_and_their_credentials_die(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        async with client(deployment.app, "203.0.113.60") as rei_client:
            code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
            rei = bearer(await register(rei_client, "rei", code))
            token = (
                await rei_client.post(
                    "/api/tokens",
                    json={"name": "cli", "current_password": PASSWORD},
                    headers=rei,
                )
            ).json()["plaintext"]
            rei_id = await user_id(deployment, admin, "rei")
            token_before = await token_probe(deployment, token)

            disabled = await http.post(f"/api/admin/users/{rei_id}/disable", headers=admin)
            access = await rei_client.get("/api/auth/me", headers=rei)
            refresh = await rei_client.post("/api/auth/refresh")
            signed_in = await login(rei_client, "rei")
            wrong_password = await login(rei_client, "rei", "not the password")
            listed = (await http.get("/api/admin/users", headers=admin)).json()
            token_after = await token_probe(deployment, token)

            enabled = await http.post(f"/api/admin/users/{rei_id}/enable", headers=admin)
            back = await login(rei_client, "rei")

    assert disabled.status_code == 200 and disabled.json()["disabled"] is True
    assert access.status_code == 401
    assert refresh.status_code == 401
    assert signed_in.status_code == 403
    assert signed_in.json()["detail"]["code"] == "account_disabled"
    # Without the password nobody learns the account is disabled.
    assert wrong_password.status_code == 401
    assert next(user for user in listed if user["username"] == "rei")["disabled"] is True
    assert (token_before, token_after) == (200, 401)
    assert enabled.status_code == 200
    assert back.status_code == 200


@pytest.mark.asyncio
async def test_an_admin_cannot_disable_themselves(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        misaka_id = await user_id(deployment, admin, "misaka")
        response = await http.post(f"/api/admin/users/{misaka_id}/disable", headers=admin)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "own_account"


@pytest.mark.asyncio
async def test_a_reset_code_sets_a_new_password_once(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        rei = await invited_user(deployment, admin, "rei")
        rei_id = await user_id(deployment, admin, "rei")
        issued = await http.post(f"/api/admin/users/{rei_id}/password-reset", headers=admin)
        code = issued.json()["code"]
        reset = await http.post(
            "/api/auth/password-reset",
            json={"code": code, "new_password": "a brand new password"},
        )
        reused = await http.post(
            "/api/auth/password-reset",
            json={"code": code, "new_password": "yet another password"},
        )
        old_session = await http.get("/api/auth/me", headers=rei)
        old_password = await login(http, "rei")
        new_password = await login(http, "rei", "a brand new password")

    assert issued.status_code == 200
    assert reset.status_code == 204, reset.text
    assert reused.status_code == 400
    assert reused.json()["detail"]["code"] == "password_reset_invalid"
    assert old_session.status_code == 401
    assert old_password.status_code == 401
    assert new_password.status_code == 200


@pytest.mark.asyncio
async def test_deletion_follows_the_application_policy(tmp_path: Path) -> None:
    async def keep_rei(user: Any, _db: Any) -> None:
        if user.username == "rei":
            raise UserDeletionRefused("rei still owns a workspace with things in it")

    deployed = await deploy(sqlite_url(tmp_path), delete_user_fn=keep_rei)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            await invited_user(deployed, admin, "rei")
            await invited_user(deployed, admin, "shinji")
            rei_id = await user_id(deployed, admin, "rei")
            shinji_id = await user_id(deployed, admin, "shinji")
            refused = await http.delete(f"/api/admin/users/{rei_id}", headers=admin)
            deleted = await http.delete(f"/api/admin/users/{shinji_id}", headers=admin)
            names = [u["username"] for u in (await http.get("/api/admin/users", headers=admin)).json()]
    finally:
        await deployed.engine.dispose()

    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "code": "user_deletion_refused",
        "message": "rei still owns a workspace with things in it",
    }
    assert deleted.status_code == 204
    assert names == ["misaka", "rei"]


@pytest.mark.asyncio
async def test_without_a_policy_no_account_is_deleted(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        await invited_user(deployment, admin, "rei")
        rei_id = await user_id(deployment, admin, "rei")
        response = await http.delete(f"/api/admin/users/{rei_id}", headers=admin)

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
            refused = await register(guest, "rei", code)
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
            joined = await register(guest, "rei")
            me = await guest.get("/api/auth/me", headers=bearer(joined))

    assert joined.status_code == 200, joined.text
    assert me.json()["is_admin"] is False


@pytest.mark.asyncio
async def test_invite_mode_still_demands_a_code(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        await first_admin(http)
        async with client(deployment.app, "203.0.113.72") as guest:
            refused = await register(guest, "rei")

    assert refused.status_code == 400
    assert refused.json()["detail"]["code"] == "invite_code_invalid"


@pytest.mark.asyncio
async def test_only_admins_create_invites_when_the_setting_says_so(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        rei = await invited_user(deployment, admin, "rei")
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=admin
        )
        before = await http.post("/api/invites", json={}, headers=rei)
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "admins"}, headers=admin
        )
        after = await http.post("/api/invites", json={}, headers=rei)
        rei_view = (await http.get("/api/invites/settings", headers=rei)).json()
        admin_still = await http.post("/api/invites", json={}, headers=admin)

    assert before.status_code == 200
    assert after.status_code == 403
    assert rei_view["can_create"] is False
    assert admin_still.status_code == 200


@pytest.mark.asyncio
async def test_by_default_only_admins_create_invites_and_a_stored_all_stays(
    deployment: Deployment,
) -> None:
    # Misaka (item 22): an instance whose admin never chose lets admins alone
    # make invites; one that chose "Everyone" keeps that choice.
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        rei = await invited_user(deployment, admin, "rei")
        shown = (await http.get("/api/admin/settings", headers=admin)).json()
        refused = await http.post("/api/invites", json={}, headers=rei)
        rei_view = (await http.get("/api/invites/settings", headers=rei)).json()
        admin_may = await http.post("/api/invites", json={}, headers=admin)
        await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=admin
        )
        await http.patch(
            "/api/admin/settings", json={"registration_mode": "invite"}, headers=admin
        )
        kept = (await http.get("/api/admin/settings", headers=admin)).json()
        allowed = await http.post("/api/invites", json={}, headers=rei)

    assert shown["invite_creators"] == "admins"
    assert refused.status_code == 403
    assert rei_view["can_create"] is False
    assert admin_may.status_code == 200
    assert kept["invite_creators"] == "all"
    assert allowed.status_code == 200


def _days_left(created: dict[str, Any]) -> Any:
    from datetime import datetime, timezone

    expires = datetime.fromisoformat(created["expires"])
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires - datetime.now(timezone.utc)


# The invite lifetime is INVITE_TTL_DAYS only. An older UI kit still reads the
# two lifetime fields and may still PATCH one: the answer is the variable,
# the PATCH is accepted and stores nothing, and a value an admin stored
# before is no longer read.
@pytest.mark.asyncio
async def test_the_lifetime_setting_is_neither_read_nor_written(deployment: Deployment) -> None:
    from datetime import timedelta

    from sqlalchemy import select

    from _admin_deploy import Setting

    async with deployment.sessions() as db:
        db.add(Setting(key="invites.default_expires_in", value="2d"))
        await db.commit()
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        shown = (await http.get("/api/admin/settings", headers=admin)).json()
        changed = await http.patch(
            "/api/admin/settings",
            json={"invite_default_expires_in": "1d", "invite_creators": "all"},
            headers=admin,
        )
        created = (await http.post("/api/invites", json={}, headers=admin)).json()
        view = (await http.get("/api/invites/settings", headers=admin)).json()
    async with deployment.sessions() as db:
        stored = (
            await db.execute(select(Setting.value).where(Setting.key == "invites.default_expires_in"))
        ).scalar_one()

    lifetime = {"invite_default_expires_in": "7d", "invite_max_expires_in": "7d"}
    assert {key: shown[key] for key in lifetime} == lifetime
    assert changed.status_code == 200
    assert {key: changed.json()[key] for key in lifetime} == lifetime
    assert changed.json()["invite_creators"] == "all"
    assert stored == "2d"
    assert timedelta(days=6, hours=23) < _days_left(created) <= timedelta(days=7)
    assert (view["default_expires_in"], view["max_expires_in"]) == ("7d", "7d")


@pytest.mark.asyncio
async def test_invite_ttl_days_sets_the_lifetime_the_settings_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta

    monkeypatch.setenv("INVITE_TTL_DAYS", "3")
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            shown = (await http.get("/api/admin/settings", headers=admin)).json()
            created = (await http.post("/api/invites", json={}, headers=admin)).json()
    finally:
        await deployed.engine.dispose()

    assert (shown["invite_default_expires_in"], shown["invite_max_expires_in"]) == ("3d", "3d")
    assert timedelta(days=2, hours=23) < _days_left(created) <= timedelta(days=3)


@pytest.mark.asyncio
async def test_an_invite_ttl_days_out_of_range_stops_the_server_starting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INVITE_TTL_DAYS", "45")
    with pytest.raises(RuntimeError, match=r"^INVITE_TTL_DAYS must be between 1 and 30, got 45$"):
        await deploy(sqlite_url(tmp_path))


def test_the_lifetime_fields_are_marked_deprecated_in_the_schema(deployment: Deployment) -> None:
    schemas = deployment.app.openapi()["components"]["schemas"]

    for model, fields in (
        ("AdminSettingsOut", ("invite_default_expires_in", "invite_max_expires_in")),
        ("InviteSettingsOut", ("default_expires_in", "max_expires_in")),
    ):
        for field in fields:
            assert schemas[model]["properties"][field].get("deprecated") is True, (model, field)
