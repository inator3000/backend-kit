"""A password reset and the account's API tokens.

``token_revoked_on_password_change`` is the application's word that a new
password ends the account's API tokens. A reset (the admin's code) is the
recovery path for a taken-over account, so it ends them too; without the
option a reset keeps them, as a password change does.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

from _admin_deploy import Deployment, client, deploy, first_admin, invited_user, running, sqlite_url


async def token_status(deployment: Deployment, token: str) -> int:
    async def whoami(user: Any = Depends(deployment.token_auth)) -> dict:
        return {"username": user.username}

    probe = FastAPI()
    probe.add_api_route("/whoami", whoami)
    async with AsyncClient(
        transport=ASGITransport(app=probe), base_url="https://api.test"
    ) as http:
        return (await http.get("/whoami", headers={"X-API-Token": token})).status_code


async def reset_with_tokens(deployment: Deployment) -> tuple[int, int, int]:
    """sam and jordan each mint a token; the admin resets sam's password.
    The reset's status, then what sam's and jordan's tokens answer."""

    async with client(deployment.app) as http:
        admin = await first_admin(http)
        sam = await invited_user(deployment, admin, "sam")
        mine = (await http.post("/api/tokens", json={"name": "cli"}, headers=admin)).json()
        theirs = (await http.post("/api/tokens", json={"name": "cli"}, headers=sam)).json()
        users = (await http.get("/api/admin/users", headers=admin)).json()
        sam_id = next(user["id"] for user in users if user["username"] == "sam")
        code = (
            await http.post(f"/api/admin/users/{sam_id}/password-reset", headers=admin)
        ).json()["code"]
        reset = await http.post(
            "/api/auth/password-reset",
            json={"code": code, "new_password": "a brand new password"},
        )
    return (
        reset.status_code,
        await token_status(deployment, theirs["plaintext"]),
        await token_status(deployment, mine["plaintext"]),
    )


@pytest.mark.asyncio
async def test_a_reset_ends_the_api_tokens_when_a_new_password_does(tmp_path: Path) -> None:
    deployed = await deploy(sqlite_url(tmp_path), token_revoked_on_password_change=True)
    try:
        async with running(deployed):
            reset, reset_account, other_account = await reset_with_tokens(deployed)
    finally:
        await deployed.engine.dispose()

    assert reset == 204
    assert reset_account == 401
    # Another account's token is not this reset's to end.
    assert other_account == 200


@pytest.mark.asyncio
async def test_a_reset_keeps_the_api_tokens_by_default(tmp_path: Path) -> None:
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed):
            reset, reset_account, other_account = await reset_with_tokens(deployed)
    finally:
        await deployed.engine.dispose()

    assert (reset, reset_account, other_account) == (204, 200, 200)
