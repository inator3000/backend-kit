"""The provider's picture as the avatar on PostgreSQL, whose upsert differs
from SQLite's: a first picture, a newer one, an upload that is kept and the
provider's picture back once the upload is deleted.

Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
postgresql+asyncpg URL whose user may create databases; the
``postgres-release-gate`` job sets it and fails if the module is skipped.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from _picture_server import BLUE, RED, picture_server
from test_oidc_picture import GREEN, LOOPBACK, _closing, _colour, _sign_in, _upload
from _oidc_deploy import deploy, first_admin

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set"),
]


@asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"oidc_picture_{secrets.token_hex(6)}"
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


async def test_the_provider_picture_follows_the_rules_on_postgres(tmp_path):
    with picture_server() as server:
        async with scratch_database() as url:
            sso = await deploy(
                tmp_path, database_url=url, registration=True, avatars=True,
                picture_policy=LOOPBACK, picture_allow_http=True,
            )
            try:
                async with sso.client() as http:
                    await first_admin(http)
                me, headers, browser = await _sign_in(sso, server.image("/a.png", RED))
                async with _closing(browser):
                    assert await _colour(browser, headers, me) == "red"
                me, headers, browser = await _sign_in(sso, server.image("/b.png", BLUE))
                async with _closing(browser):
                    assert await _colour(browser, headers, me) == "blue"
                    await _upload(browser, headers, GREEN)
                me, headers, browser = await _sign_in(sso, server.image("/c.png", RED))
                async with _closing(browser):
                    assert await _colour(browser, headers, me) == "green"
                    assert (await browser.delete("/api/auth/avatar", headers=headers)).status_code == 204
                me, headers, browser = await _sign_in(sso, server.url("/c.png"))
                async with _closing(browser):
                    assert await _colour(browser, headers, me) == "red"
                assert server.hits["/c.png"] == 1
            finally:
                await sso.engine.dispose()
