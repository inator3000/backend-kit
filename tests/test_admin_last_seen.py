"""The admin list's "last seen" is the account's own activity."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import select

from _admin_deploy import User, client, deploy, first_admin, invited_user, running, sqlite_url


@pytest.mark.asyncio
async def test_disabling_an_account_does_not_move_its_last_seen(tmp_path: Path) -> None:
    deployment = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployment), client(deployment.app) as http:
            admin = await first_admin(http)
            await invited_user(deployment, admin, "rei")
            async with deployment.sessions() as db:
                rei = str(
                    (await db.execute(select(User.id).where(User.username == "rei"))).scalar_one()
                )

            async def rei_row() -> dict:
                rows = (await http.get("/api/admin/users", headers=admin)).json()
                return next(row for row in rows if row["id"] == rei)

            before = (await rei_row())["last_seen"]
            await asyncio.sleep(1.1)
            disabled = await http.post(f"/api/admin/users/{rei}/disable", headers=admin)
            after = await rei_row()
    finally:
        await deployment.engine.dispose()

    assert before is not None
    assert disabled.status_code == 200, disabled.text
    assert after["disabled"] is True
    # Rei did nothing in between: the admin's click is not Rei's activity.
    assert after["last_seen"] == before
