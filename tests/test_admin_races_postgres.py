"""The races of the admin model, on PostgreSQL where they can happen.

Two first registrations at once must make one admin, two admins demoting
each other at once must leave one, and one admin promoting or enabling an
account while another disables it must not deadlock. SQLite serialises
writers, so only PostgreSQL shows whether the database guards hold.
Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
postgresql+asyncpg URL whose user may create databases; the
``postgres-release-gate`` job sets it and fails if the module is skipped.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from _admin_deploy import (
    BOOTSTRAP_CODE,
    User,
    bearer,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    register,
    running,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
# Each write sleeps this long in a trigger, so without a guard both
# transactions read before either commits.
WRITE_DELAY_SECONDS = 0.3
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    from sqlalchemy import make_url

    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"admin_races_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield make_url(POSTGRES_URL).set(database=name).render_as_string(
                hide_password=False
            )
        finally:
            async with server.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        await server.dispose()


async def slow_user_writes(deployment) -> None:
    async with deployment.engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE FUNCTION slow_user_write() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                f"PERFORM pg_sleep({WRITE_DELAY_SECONDS}); RETURN NEW; END $$"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER slow_user_write BEFORE INSERT OR UPDATE ON users "
                "FOR EACH ROW EXECUTE FUNCTION slow_user_write()"
            )
        )


@pytest.mark.asyncio
async def test_simultaneous_first_registrations_make_one_admin() -> None:
    async with scratch_database() as url:
        deployment = await deploy(url)
        try:
            await slow_user_writes(deployment)
            async with running(deployment):
                clients = [client(deployment.app, f"203.0.113.{n}") for n in range(4)]
                try:
                    responses = await asyncio.gather(
                        *(
                            register(http, f"first{n}", BOOTSTRAP_CODE)
                            for n, http in enumerate(clients)
                        )
                    )
                finally:
                    for http in clients:
                        await http.aclose()
            async with deployment.sessions() as db:
                users = (
                    await db.execute(select(func.count()).select_from(User))
                ).scalar_one()
                admins = (
                    await db.execute(
                        select(func.count())
                        .select_from(User)
                        .where(User.is_admin.is_(True))
                    )
                ).scalar_one()
        finally:
            await deployment.engine.dispose()

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 409, 409, 409], [r.text for r in responses]
    assert {
        response.json()["detail"]["code"]
        for response in responses
        if response.status_code == 409
    } == {"bootstrap_already_claimed"}
    assert (users, admins) == (1, 1)


@pytest.mark.asyncio
async def test_two_admins_demoting_each_other_at_once_leave_one() -> None:
    async with scratch_database() as url:
        deployment = await deploy(url)
        try:
            async with running(deployment), client(deployment.app) as http:
                misaka = await first_admin(http)
                await invited_user(deployment, misaka, "rei")
                users = (await http.get("/api/admin/users", headers=misaka)).json()
                ids = {user["username"]: user["id"] for user in users}
                await http.patch(
                    f"/api/admin/users/{ids['rei']}",
                    json={"is_admin": True},
                    headers=misaka,
                )
                async with client(deployment.app, "203.0.113.90") as rei_client:
                    rei = bearer(await login(rei_client, "rei"))
                    await slow_user_writes(deployment)
                    responses = await asyncio.gather(
                        http.patch(
                            f"/api/admin/users/{ids['rei']}",
                            json={"is_admin": False},
                            headers=misaka,
                        ),
                        rei_client.patch(
                            f"/api/admin/users/{ids['misaka']}",
                            json={"is_admin": False},
                            headers=rei,
                        ),
                    )
            async with deployment.sessions() as db:
                admins = (
                    await db.execute(
                        select(func.count())
                        .select_from(User)
                        .where(User.is_admin.is_(True))
                    )
                ).scalar_one()
        finally:
            await deployment.engine.dispose()

    assert sorted(r.status_code for r in responses) == [200, 409], [
        r.text for r in responses
    ]
    assert admins == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["promote", "enable"])
async def test_a_promotion_or_an_enable_beside_a_disable_does_not_deadlock(change: str) -> None:
    async with scratch_database() as url:
        deployment = await deploy(url)
        try:
            async with running(deployment), client(deployment.app) as http:
                misaka = await first_admin(http)
                await invited_user(deployment, misaka, "rei")
                await invited_user(deployment, misaka, "asuka")
                users = (await http.get("/api/admin/users", headers=misaka)).json()
                ids = {user["username"]: user["id"] for user in users}
                await http.patch(
                    f"/api/admin/users/{ids['rei']}",
                    json={"is_admin": True},
                    headers=misaka,
                )
                if change == "enable":
                    await http.post(f"/api/admin/users/{ids['asuka']}/disable", headers=misaka)
                async with client(deployment.app, "203.0.113.91") as rei_client:
                    rei = bearer(await login(rei_client, "rei"))
                    await slow_user_writes(deployment)
                    responses = await asyncio.gather(
                        http.patch(
                            f"/api/admin/users/{ids['asuka']}",
                            json={"is_admin": True},
                            headers=misaka,
                        )
                        if change == "promote"
                        else http.post(
                            f"/api/admin/users/{ids['asuka']}/enable", headers=misaka
                        ),
                        rei_client.post(
                            f"/api/admin/users/{ids['asuka']}/disable", headers=rei
                        ),
                    )
        finally:
            await deployment.engine.dispose()

    # Both answer, in whichever order the database ran them.
    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
