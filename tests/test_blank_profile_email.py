"""A blank email is no email, in registration and in PATCH /auth/me.

A client that sends ``""`` for an empty email field (ui-kit's sign-up form
does) stored ``""``, which took the unique slot: the next account sending
``""`` was refused with "Username or email already registered".
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

import _admin_deploy as d


@pytest.mark.asyncio
async def test_accounts_that_send_a_blank_email_register_and_update(
    tmp_path: Path,
) -> None:
    deployment = await d.deploy(d.sqlite_url(tmp_path))
    answers: dict[str, int] = {}
    async with d.running(deployment), d.client(deployment.app) as http:
        admin = await d.first_admin(http)
        bob = await d.invited_user(deployment, admin, "bob")
        for name, headers in (("jordan", admin), ("bob", bob)):
            async with d.client(
                deployment.app, f"203.0.113.{20 + len(answers)}"
            ) as own:
                answer = await own.patch(
                    "/api/auth/me", json={"email": " "}, headers=headers
                )
                answers[f"patch {name}"] = answer.status_code
        for name in ("carol", "dave"):
            created = await http.post("/api/invites", json={}, headers=admin)
            async with d.client(
                deployment.app, f"203.0.113.{40 + len(answers)}"
            ) as own:
                answer = await own.post(
                    "/api/auth/register",
                    json={
                        "username": name,
                        "password": d.PASSWORD,
                        "invite_code": created.json()["code"],
                        "email": "",
                    },
                )
                answers[f"register {name}"] = answer.status_code
    async with deployment.sessions() as db:
        emails = set((await db.execute(select(d.User.email))).scalars())
    await deployment.engine.dispose()
    assert answers == dict.fromkeys(answers, 200)
    assert emails == {None}
