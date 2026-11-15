"""``GET /tokens/whoami``: the request a new token's quick start shows.

Misaka (item 25): the quick start after "Token created" pointed at a URL
that did not exist. This route answers the token alone (``X-API-Token``),
says whose it is and which token, and refuses a request without one; a
signed-in browser gets its own account.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from inator_backend_kit.datetimes import as_utc

from test_password_change import PASSWORD, add_user, browser, sign_in
from test_token_password import deploy, mint


@pytest.mark.asyncio
async def test_a_new_token_alone_answers_whoami_with_its_owner_and_name(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_requires_password=True)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            access = await sign_in(tab)
            minted = (
                await mint(tab, access, current_password=PASSWORD, expiresIn="30d")
            ).json()
            by_token = await tab.get(
                "/tokens/whoami", headers={"X-API-Token": minted["plaintext"]}
            )
            by_session = await tab.get(
                "/tokens/whoami", headers={"Authorization": f"Bearer {access}"}
            )
            bad = await tab.get("/tokens/whoami", headers={"X-API-Token": "test_nope"})
            none = await tab.get("/tokens/whoami")

        assert by_token.status_code == 200, by_token.text
        body = by_token.json()
        assert body["via"] == "api_token"
        assert body["token_name"] == "cli"
        expires = as_utc(datetime.fromisoformat(body["token_expires_at"]))
        left = expires - datetime.now(timezone.utc)
        assert timedelta(days=29, hours=23) < left <= timedelta(days=30)
        assert body["workspace_id"] is None, "a token of no workspace"
        assert body["username"] == by_session.json()["username"]
        assert by_session.status_code == 200
        assert by_session.json()["via"] == "jwt"
        assert by_session.json()["token_name"] is None
        assert bad.status_code == 401
        assert none.status_code == 401
        assert "/tokens/whoami" in deployment.app.openapi()["paths"]
    finally:
        await deployment.engine.dispose()
