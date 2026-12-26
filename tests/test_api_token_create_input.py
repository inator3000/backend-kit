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


@pytest.mark.asyncio
async def test_scopes_are_refused_where_tokens_have_none(tmp_path: Path) -> None:
    """Whoever asks for a read-only token must not get one that writes."""

    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            refused = [
                await http.post(
                    "/api/tokens", json={"name": "report", "scopes": scopes}, headers=admin
                )
                for scopes in (["read"], [], "read")
            ]
            # An older page sends fields that are no longer read, or no choice.
            old_page = await http.post(
                "/api/tokens",
                json={"name": "backup", "currentPassword": "x", "scopes": None},
                headers=admin,
            )
            listed = (await http.get("/api/tokens", headers=admin)).json()
    finally:
        await deployment.engine.dispose()

    assert [answer.status_code for answer in refused] == [422, 422, 422]
    assert all("scopes" in answer.json()["detail"][0]["msg"] for answer in refused)
    assert old_page.status_code == 200, old_page.text
    assert [token["name"] for token in listed] == ["backup"]
