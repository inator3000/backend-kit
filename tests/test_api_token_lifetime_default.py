"""The lifetime ``POST /tokens`` gives a token whose request names none."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _admin_deploy import client, deploy, first_admin, running, sqlite_url


@pytest.mark.asyncio
async def test_an_empty_or_null_lifetime_is_the_default_and_only_never_is_never(
    tmp_path: Path,
) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            created = {
                label: await http.post("/api/tokens", json=body, headers=admin)
                for label, body in {
                    "omitted": {"name": "omitted"},
                    "empty": {"name": "empty", "expiresIn": ""},
                    "null": {"name": "null", "expiresIn": None},
                    "never": {"name": "never", "expiresIn": "never"},
                }.items()
            }
    finally:
        await deployment.engine.dispose()

    for response in created.values():
        assert response.status_code == 200, response.text
    expires = {label: response.json()["expires"] for label, response in created.items()}
    assert expires["never"] is None
    default_end = datetime.now(timezone.utc) + timedelta(days=90)
    for label in ("omitted", "empty", "null"):
        assert expires[label] is not None, label
        expires_at = datetime.fromisoformat(expires[label])
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        assert abs(expires_at - default_end) < timedelta(minutes=5), label
