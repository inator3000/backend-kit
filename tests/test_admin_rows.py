"""What the admin routes say each admin may do to each account, and the
rules those flags stand for: one's own account, the last admin."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from inator_backend_kit.admin import (
    DISABLED_REASON,
    LAST_ADMIN_REASON,
    NO_DELETION_REASON,
    OWN_ACCOUNT_REASON,
    OWN_PASSWORD_RESET_REASON,
    AdminUserOut,
    AdminUserReasonsOut,
    AdminUserRowOut,
    admin_user_rows,
)

from _admin_deploy import (
    Deployment,
    bearer,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    running,
    sqlite_url,
)

FLAGS = ("can_disable", "can_delete", "can_change_admin", "can_reset_password")


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed):
            yield deployed
    finally:
        await deployed.engine.dispose()


def by_name(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["username"]: row for row in rows}


def flags(row: dict[str, Any]) -> dict[str, Any]:
    return {name: row[name] for name in FLAGS} | {"reasons": row["reasons"]}


async def rows(http: Any, admin: dict[str, str]) -> dict[str, dict[str, Any]]:
    response = await http.get("/api/admin/users", headers=admin)
    assert response.status_code == 200, response.text
    return by_name(response.json())


@pytest.mark.asyncio
async def test_an_admin_cannot_take_their_own_admin_role(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        misaka = await first_admin(http)
        await invited_user(deployment, misaka, "rei")
        ids = {name: row["id"] for name, row in (await rows(http, misaka)).items()}
        await http.patch(f"/api/admin/users/{ids['rei']}", json={"is_admin": True}, headers=misaka)
        own = await http.patch(
            f"/api/admin/users/{ids['misaka']}", json={"is_admin": False}, headers=misaka
        )
        async with client(deployment.app, "203.0.113.51") as rei_client:
            rei = bearer(await login(rei_client, "rei"))
            by_another = await rei_client.patch(
                f"/api/admin/users/{ids['misaka']}", json={"is_admin": False}, headers=rei
            )

    # Another admin exists, so it is not the last-admin rule: it is one's own.
    assert own.status_code == 409
    assert own.json()["detail"] == {
        "code": "own_account",
        "message": "You cannot remove your own admin role; another admin can",
    }
    assert by_another.status_code == 200, by_another.text
    assert by_another.json()["is_admin"] is False


@pytest.mark.asyncio
async def test_each_row_says_what_the_admin_may_do_to_it_and_why_not(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        misaka = await first_admin(http)
        await invited_user(deployment, misaka, "rei")
        await invited_user(deployment, misaka, "shinji")
        ids = {name: row["id"] for name, row in (await rows(http, misaka)).items()}
        await http.post(f"/api/admin/users/{ids['shinji']}/disable", headers=misaka)
        listed = await rows(http, misaka)

    assert flags(listed["misaka"]) == {
        "can_disable": False,
        "can_delete": False,
        "can_change_admin": False,
        "can_reset_password": False,
        "reasons": {
            "disable": OWN_ACCOUNT_REASON,
            # No delete_user_fn: nobody is deleted, whoever it is.
            "delete": NO_DELETION_REASON,
            "change_admin": OWN_ACCOUNT_REASON,
            "reset_password": OWN_PASSWORD_RESET_REASON,
        },
    }
    assert flags(listed["rei"]) == {
        "can_disable": True,
        "can_delete": False,
        "can_change_admin": True,
        "can_reset_password": True,
        "reasons": {
            "disable": None,
            "delete": NO_DELETION_REASON,
            "change_admin": None,
            "reset_password": None,
        },
    }
    # A disabled account may be enabled (the same flag), but gets no reset code.
    assert flags(listed["shinji"])["can_disable"] is True
    assert flags(listed["shinji"])["can_reset_password"] is False
    assert listed["shinji"]["reasons"]["reset_password"] == DISABLED_REASON


@pytest.mark.asyncio
async def test_with_a_deletion_policy_only_ones_own_account_cannot_be_deleted(
    tmp_path: Path,
) -> None:
    async def delete(_user: Any, _db: Any) -> None:
        return None

    deployed = await deploy(sqlite_url(tmp_path), delete_user_fn=delete)
    try:
        async with running(deployed), client(deployed.app) as http:
            misaka = await first_admin(http)
            await invited_user(deployed, misaka, "rei")
            listed = await rows(http, misaka)
    finally:
        await deployed.engine.dispose()

    assert (listed["misaka"]["can_delete"], listed["misaka"]["reasons"]["delete"]) == (
        False,
        OWN_ACCOUNT_REASON,
    )
    assert (listed["rei"]["can_delete"], listed["rei"]["reasons"]["delete"]) == (True, None)


@pytest.mark.asyncio
async def test_a_command_answers_the_changed_row_with_its_flags(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        misaka = await first_admin(http)
        await invited_user(deployment, misaka, "rei")
        ids = {name: row["id"] for name, row in (await rows(http, misaka)).items()}
        disabled = await http.post(f"/api/admin/users/{ids['rei']}/disable", headers=misaka)
        enabled = await http.post(f"/api/admin/users/{ids['rei']}/enable", headers=misaka)
        promoted = await http.patch(
            f"/api/admin/users/{ids['rei']}", json={"is_admin": True}, headers=misaka
        )
        own = await http.patch(
            f"/api/admin/users/{ids['misaka']}", json={"is_admin": True}, headers=misaka
        )

    assert disabled.json()["disabled"] is True
    assert disabled.json()["can_reset_password"] is False
    assert disabled.json()["reasons"]["reset_password"] == DISABLED_REASON
    assert enabled.json()["can_reset_password"] is True
    assert promoted.json()["is_admin"] is True and promoted.json()["can_change_admin"] is True
    # Making oneself an admin again is allowed (nothing changes); the row is still one's own.
    assert own.status_code == 200
    assert own.json()["can_change_admin"] is False
    assert own.json()["reasons"]["change_admin"] == OWN_ACCOUNT_REASON


def _user(name: str, *, admin: bool = False, disabled: bool = False) -> AdminUserOut:
    return AdminUserOut(
        id=name, username=name, created=None, last_seen=None, is_admin=admin, disabled=disabled
    )


def test_the_last_enabled_admin_cannot_lose_the_role_be_disabled_or_deleted() -> None:
    # As a caller that is not one of the accounts sees them (a CLI): the
    # only enabled admin is the last; a disabled admin does not count.
    listed = {
        row.username: row
        for row in admin_user_rows(
            [_user("misaka", admin=True), _user("rei", admin=True, disabled=True), _user("shinji")],
            actor_id="cli",
            deletes=True,
        )
    }

    assert listed["misaka"].reasons == AdminUserReasonsOut(
        disable=LAST_ADMIN_REASON, delete=LAST_ADMIN_REASON, change_admin=LAST_ADMIN_REASON
    )
    assert (listed["misaka"].can_disable, listed["misaka"].can_delete, listed["misaka"].can_change_admin) == (
        False,
        False,
        False,
    )
    assert listed["rei"].can_change_admin is True
    assert listed["shinji"].can_change_admin is True


def test_two_enabled_admins_are_not_the_last() -> None:
    listed = admin_user_rows(
        [_user("misaka", admin=True), _user("rei", admin=True)], actor_id="cli", deletes=True
    )

    assert [row.can_change_admin for row in listed] == [True, True]


@pytest.mark.asyncio
async def test_the_applications_hook_words_each_row(tmp_path: Path) -> None:
    seen: list[str] = []

    def thing_rows(row: AdminUserRowOut, admin_id: str) -> AdminUserRowOut:
        seen.append(admin_id)
        return row.model_copy(
            update={
                "reasons": row.reasons.model_copy(
                    update={"delete": "Thinginator doesn’t delete accounts: disable it instead"}
                )
            }
        )

    deployed = await deploy(sqlite_url(tmp_path), admin_user_row_fn=thing_rows)
    try:
        async with running(deployed), client(deployed.app) as http:
            misaka = await first_admin(http)
            await invited_user(deployed, misaka, "rei")
            listed = await rows(http, misaka)
            disabled = await http.post(
                f"/api/admin/users/{listed['rei']['id']}/disable", headers=misaka
            )
    finally:
        await deployed.engine.dispose()

    assert {row["reasons"]["delete"] for row in listed.values()} == {
        "Thinginator doesn’t delete accounts: disable it instead"
    }
    assert disabled.json()["reasons"]["delete"] == (
        "Thinginator doesn’t delete accounts: disable it instead"
    )
    # The kit's own flags stay under the hook's word.
    assert listed["misaka"]["reasons"]["disable"] == OWN_ACCOUNT_REASON
    assert set(seen) == {listed["misaka"]["id"]}


@pytest.mark.asyncio
async def test_the_hook_cannot_offer_what_the_kit_refuses_and_flags_follow_reasons(
    tmp_path: Path,
) -> None:
    async def delete(_user: Any, _db: Any) -> None:
        return None

    def everything_on(row: AdminUserRowOut, _admin_id: str) -> AdminUserRowOut:
        # Clears every reason and sets every flag; refuses rei's deletion in words only.
        reasons = AdminUserReasonsOut(delete="rei owns things" if row.username == "rei" else None)
        return row.model_copy(
            update={
                "can_disable": True,
                "can_delete": True,
                "can_change_admin": True,
                "can_reset_password": True,
                "reasons": reasons,
            }
        )

    deployed = await deploy(
        sqlite_url(tmp_path), delete_user_fn=delete, admin_user_row_fn=everything_on
    )
    try:
        async with running(deployed), client(deployed.app) as http:
            misaka = await first_admin(http)
            await invited_user(deployed, misaka, "rei")
            listed = await rows(http, misaka)
    finally:
        await deployed.engine.dispose()

    # The kit's refusals of one's own account stay, with its reasons.
    assert flags(listed["misaka"]) == {
        "can_disable": False,
        "can_delete": False,
        "can_change_admin": False,
        "can_reset_password": False,
        "reasons": {
            "disable": OWN_ACCOUNT_REASON,
            "delete": OWN_ACCOUNT_REASON,
            "change_admin": OWN_ACCOUNT_REASON,
            "reset_password": OWN_PASSWORD_RESET_REASON,
        },
    }
    # A reason the hook gives is a refusal: the flag says so too.
    assert (listed["rei"]["can_delete"], listed["rei"]["reasons"]["delete"]) == (
        False,
        "rei owns things",
    )
    assert listed["rei"]["can_disable"] is True


@pytest.mark.asyncio
async def test_a_hook_that_fails_rolls_the_command_back(tmp_path: Path) -> None:
    def fails_on_disabled(row: AdminUserRowOut, _admin_id: str) -> AdminUserRowOut:
        if row.disabled:
            raise RuntimeError("the application's row hook broke")
        return row

    def answers_no_row(row: AdminUserRowOut, _admin_id: str) -> Any:
        return {"reasons": None} if row.is_admin and row.username == "rei" else row

    for hook, change in (
        (fails_on_disabled, ("POST", "disable", None)),
        (answers_no_row, ("PATCH", "", {"is_admin": True})),
    ):
        deployed = await deploy(sqlite_url(tmp_path), admin_user_row_fn=hook)
        try:
            async with running(deployed), client(deployed.app) as http:
                misaka = await first_admin(http)
                rei = await invited_user(deployed, misaka, "rei")
                rei_id = (await rows(http, misaka))["rei"]["id"]
                method, action, body = change
                path = f"/api/admin/users/{rei_id}" + (f"/{action}" if action else "")
                with pytest.raises((RuntimeError, TypeError)):
                    await http.request(method, path, json=body, headers=misaka)
                after = (await rows(http, misaka))["rei"]
                still_signed_in = await http.get("/api/auth/me", headers=rei)
        finally:
            await deployed.engine.dispose()

        assert (after["disabled"], after["is_admin"]) == (False, False), hook.__name__
        assert still_signed_in.status_code == 200, hook.__name__


@pytest.mark.asyncio
async def test_the_row_hook_needs_the_admin_router(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="admin_user_row_fn needs setting_model"):
        await deploy(sqlite_url(tmp_path), setting_model=None, admin_user_row_fn=lambda row, _: row)
