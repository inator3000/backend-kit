"""PostgreSQL proof of the character policy: NUL answers 422, not a 500.

PostgreSQL refuses NUL in text, so before the policy a NUL in a profile
field, a token name or an application's bounded string reached the database
and failed there. The cases of ``test_storable_text.py`` run here against a
scratch database. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
role may CREATE DATABASE; in CI the ``postgres-release-gate`` job sets it and
fails if the test is skipped.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import create_async_engine

from test_storable_text import (
    assert_notes_keep_lines_and_refuse_the_rest,
    assert_refusals_name_the_field,
    assert_single_line_text_is_stored,
    assert_unstorable_lookups_answer_not_found,
    deploy_notes,
    deploy_text_routes,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"storable_text_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield (
                make_url(POSTGRES_URL)
                .set(database=name)
                .render_as_string(hide_password=False)
            )
        finally:
            async with server.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        await server.dispose()


@pytest.mark.asyncio
async def test_kit_text_fields_refuse_nul_on_postgresql() -> None:
    async with scratch_database() as url:
        deployment = await deploy_text_routes(url)
        try:
            await assert_refusals_name_the_field(deployment)
            await assert_unstorable_lookups_answer_not_found(deployment)
            await assert_single_line_text_is_stored(deployment)
        finally:
            await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_bounded_strings_refuse_nul_and_keep_lines_on_postgresql() -> None:
    async with scratch_database() as url:
        deployment = await deploy_notes(url)
        try:
            await assert_notes_keep_lines_and_refuse_the_rest(deployment)
        finally:
            await deployment.engine.dispose()
