"""What ``POST /tokens`` makes of the name it is given."""

from __future__ import annotations

from pathlib import Path

import pytest

from _admin_deploy import client, deploy, first_admin, running, sqlite_url


@pytest.mark.asyncio
async def test_a_blank_token_name_is_refused_and_a_padded_one_is_trimmed(
    tmp_path: Path,
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            blank = await http.post(
                "/api/tokens", json={"name": "   "}, headers=admin
            )
            padded = await http.post(
                "/api/tokens", json={"name": "  backup job "}, headers=admin
            )
            listed = (await http.get("/api/tokens", headers=admin)).json()
    finally:
        await deployment.engine.dispose()

    assert blank.status_code == 422
    assert blank.json()["detail"][0]["loc"][-1] == "name"
    assert padded.status_code == 200, padded.text
    assert [token["name"] for token in listed] == ["backup job"]
