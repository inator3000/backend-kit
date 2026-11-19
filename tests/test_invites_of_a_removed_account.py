"""An invite speaks for the account that made it.

Disabling an account revokes the invites it made that registered nobody yet,
and so does taking an admin's role while only admins may invite: neither
person may let anyone in any more. Wired like Thinginator (``_admin_deploy``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import AsyncClient

from _admin_deploy import (
    Deployment,
    client,
    deploy,
    first_admin,
    invited_user,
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


async def account_id(http: AsyncClient, admin: dict[str, str], username: str) -> str:
    users = (await http.get("/api/admin/users", headers=admin)).json()
    return next(user["id"] for user in users if user["username"] == username)


async def invite(http: AsyncClient, headers: dict[str, str]) -> str:
    created = await http.post("/api/invites", json={}, headers=headers)
    assert created.status_code == 200, created.text
    return created.json()["code"]


async def registers(deployment: Deployment, username: str, code: str) -> int:
    async with client(deployment.app, "203.0.113.99") as elsewhere:
        return (await register(elsewhere, username, code)).status_code


@pytest.mark.asyncio
async def test_a_disabled_accounts_invites_register_nobody(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        opened = await http.patch(
            "/api/admin/settings", json={"invite_creators": "all"}, headers=admin
        )
        assert opened.status_code == 200, opened.text
        rei = await invited_user(deployment, admin, "rei")
        reis_code = await invite(http, rei)
        admins_code = await invite(http, admin)
        rei_id = await account_id(http, admin, "rei")

        disabled = await http.post(f"/api/admin/users/{rei_id}/disable", headers=admin)

    assert disabled.status_code == 200, disabled.text
    assert await registers(deployment, "rei-again", reis_code) == 400
    # Only the disabled account's invites: the admin's still let someone in.
    assert await registers(deployment, "asuka", admins_code) == 200


@pytest.mark.asyncio
async def test_an_invite_made_as_admin_ends_with_the_role(deployment: Deployment) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        rei = await invited_user(deployment, admin, "rei")
        rei_id = await account_id(http, admin, "rei")
        promoted = await http.patch(
            f"/api/admin/users/{rei_id}", json={"is_admin": True}, headers=admin
        )
        assert promoted.status_code == 200, promoted.text
        code = await invite(http, rei)

        demoted = await http.patch(
            f"/api/admin/users/{rei_id}", json={"is_admin": False}, headers=admin
        )

    assert demoted.status_code == 200, demoted.text
    assert await registers(deployment, "friend-of-rei", code) == 400


@pytest.mark.asyncio
async def test_a_member_who_may_invite_keeps_the_invites_made_as_admin(
    deployment: Deployment,
) -> None:
    async with client(deployment.app) as http:
        admin = await first_admin(http)
        await http.patch("/api/admin/settings", json={"invite_creators": "all"}, headers=admin)
        rei = await invited_user(deployment, admin, "rei")
        rei_id = await account_id(http, admin, "rei")
        await http.patch(f"/api/admin/users/{rei_id}", json={"is_admin": True}, headers=admin)
        code = await invite(http, rei)

        demoted = await http.patch(
            f"/api/admin/users/{rei_id}", json={"is_admin": False}, headers=admin
        )

    assert demoted.status_code == 200, demoted.text
    assert await registers(deployment, "friend-of-rei", code) == 200
