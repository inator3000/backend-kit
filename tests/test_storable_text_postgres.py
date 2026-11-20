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

from typing import Annotated, Any

import pytest
from fastapi import FastAPI
from sqlalchemy import make_url, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import StrictRequestModel
from inator_backend_kit.validation import bounded_json
from test_storable_text import (
    TextDeployment,
    client,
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


class SettingsBase(DeclarativeBase):
    pass


class Setting(SettingsBase):
    __tablename__ = "settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB)


class SettingIn(StrictRequestModel):
    value: Annotated[dict[str, Any], bounded_json(max_bytes=4096)]


@pytest.mark.asyncio
async def test_a_nul_in_a_bounded_json_value_is_a_422_not_a_jsonb_500() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(SettingsBase.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            app = FastAPI()

            @app.post("/settings", status_code=201)
            async def add_setting(payload: SettingIn) -> dict[str, int]:
                async with sessions() as db:
                    setting = Setting(value=payload.value)
                    db.add(setting)
                    await db.commit()
                    return {"id": setting.id}

            deployment = TextDeployment(app=app, engine=engine, sessions=sessions)
            async with client(deployment) as tab:
                refused = await tab.post(
                    "/settings", json={"value": {"labels": ["ok", "a\x00b"]}}
                )
                kept = await tab.post(
                    "/settings", json={"value": {"note": "line\nbreak"}}
                )
            assert refused.status_code == 422, refused.text
            assert [
                (error["loc"][:2], error["type"]) for error in refused.json()["detail"]
            ] == [(["body", "value"], "text_unstorable")]
            assert kept.status_code == 201, kept.text
            async with sessions() as db:
                stored = (await db.execute(select(Setting.value))).scalars().all()
            assert stored == [{"note": "line\nbreak"}]
        finally:
            await engine.dispose()
