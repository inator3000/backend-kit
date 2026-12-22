"""The application's part of disabling an account (``disable_user_fn``).

Its own invites, for example a workspace's, speak for the account that made
them just as the kit's do. The hook ends them in the disabling transaction.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from _admin_deploy import (
    Invite,
    User,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    running,
    sqlite_url,
)


@pytest.mark.asyncio
async def test_the_hook_changes_the_applications_rows_with_the_account(tmp_path: Path) -> None:
    seen: list[tuple[str, bool]] = []

    async def mark(user: Any, db: AsyncSession) -> None:
        seen.append((user.username, user.disabled_at is not None))
        # Stands in for an application's own table.
        await db.execute(
            update(Invite).where(Invite.used_by_user_id == user.id).values(code_hint="gone")
        )

    deployed = await deploy(sqlite_url(tmp_path), disable_user_fn=mark)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            sam = await invited_user(deployed, admin, "sam")
            sam_id = (await http.get("/api/auth/me", headers=sam)).json()["id"]
            disabled = await http.post(f"/api/admin/users/{sam_id}/disable", headers=admin)
        async with deployed.sessions() as db:
            hints = (await db.execute(select(Invite.code_hint))).scalars().all()
    finally:
        await deployed.engine.dispose()

    assert disabled.status_code == 200, disabled.text
    assert seen == [("sam", True)]
    assert hints == ["gone"]


@pytest.mark.asyncio
async def test_a_failing_hook_leaves_the_account_enabled(tmp_path: Path) -> None:
    async def fail(user: Any, db: AsyncSession) -> None:
        raise RuntimeError("the application could not")

    deployed = await deploy(sqlite_url(tmp_path), disable_user_fn=fail)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            sam = await invited_user(deployed, admin, "sam")
            sam_id = (await http.get("/api/auth/me", headers=sam)).json()["id"]
            with pytest.raises(RuntimeError):
                await http.post(f"/api/admin/users/{sam_id}/disable", headers=admin)
            still_signed_in = await http.get("/api/auth/me", headers=sam)
            signs_in = await login(http, "sam")
        async with deployed.sessions() as db:
            disabled_at = (
                await db.execute(select(User.disabled_at).where(User.username == "sam"))
            ).scalar_one()
    finally:
        await deployed.engine.dispose()

    assert disabled_at is None
    assert still_signed_in.status_code == 200
    assert signs_in.status_code == 200
