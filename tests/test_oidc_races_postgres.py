"""Removing a sign-in method twice at once, on PostgreSQL where it can race.

An account with a password and one linked identity may drop either, not
both. Removing the password and unlinking the identity from two tabs at
once must leave one of them: each request counts the other method, so
without a guard both would pass and the account would have no way in.
SQLite serialises writers, so only PostgreSQL shows whether the guard
holds. Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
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
from sqlalchemy import func, make_url, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from _oidc_deploy import PASSWORD, OidcIdentity, User, deploy, first_admin, invited, link

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
# Each write sleeps this long in a trigger, so without a guard both
# requests read the account before either commits.
WRITE_DELAY_SECONDS = 1.5
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set"),
]


@asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"oidc_races_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield make_url(POSTGRES_URL).set(database=name).render_as_string(hide_password=False)
        finally:
            async with server.connect() as connection:
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await server.dispose()


async def slow_writes(engine) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE FUNCTION slow_write() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                f"PERFORM pg_sleep({WRITE_DELAY_SECONDS}); "
                "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW; END $$"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER slow_user_write BEFORE UPDATE ON users "
                "FOR EACH ROW EXECUTE FUNCTION slow_write()"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER slow_identity_delete BEFORE DELETE ON oidc_identities "
                "FOR EACH ROW EXECUTE FUNCTION slow_write()"
            )
        )


async def test_removing_the_password_and_unlinking_at_once_leave_a_way_in(tmp_path) -> None:
    async with scratch_database() as url:
        sso = await deploy(tmp_path, database_url=url)
        try:
            async with sso.client() as http:
                admin = await first_admin(http)
            user = await invited(sso, admin, "asuka")
            async with sso.client() as http:
                await link(http, user, sso.idp, subject="asuka-sub")
                methods = (await http.get("/api/auth/sign-in-methods", headers=user)).json()
            [identity] = methods["identities"]
            assert methods["can_remove_password"] is True and identity["can_unlink"] is True
            await slow_writes(sso.engine)

            async def remove_password():
                async with sso.client("203.0.113.21") as tab:
                    return await tab.post(
                        "/api/auth/password/remove",
                        json={"current_password": PASSWORD},
                        headers=user,
                    )

            async def unlink():
                async with sso.client("203.0.113.22") as tab:
                    return await tab.post(
                        f"/api/auth/identities/{identity['id']}/unlink",
                        json={"current_password": PASSWORD},
                        headers=user,
                    )

            removed, unlinked = await asyncio.gather(remove_password(), unlink())
            async with sso.sessions() as db:
                account = (
                    await db.execute(select(User).where(User.username == "asuka"))
                ).scalar_one()
                identities = (
                    await db.execute(
                        select(func.count())
                        .select_from(OidcIdentity)
                        .where(OidcIdentity.user_id == account.id)
                    )
                ).scalar_one()
        finally:
            assert sso.engine is not None
            await sso.engine.dispose()

    statuses = sorted([removed.status_code, unlinked.status_code])
    assert statuses == [200, 409], [removed.text, unlinked.text]
    refused = removed if removed.status_code == 409 else unlinked
    assert refused.json()["detail"]["code"] == "last_sign_in_method"
    assert bool(account.password_hash) or identities == 1
