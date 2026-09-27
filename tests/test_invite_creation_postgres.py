"""PostgreSQL proof that the unused-invite cap holds under parallel POSTs.

SQLite cannot show this: it has no row locks, so the count-then-insert the
cap relies on is only serialised on PostgreSQL. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
role may CREATE DATABASE; asyncpg is in the locked ``test`` extra. For
example::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_invite_creation_postgres.py

It works in a scratch database that it creates and drops. In CI the
``postgres-release-gate`` job sets the URL and fails if the test is skipped.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL, func, make_url, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit import (
    InvitesConfig,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    create_invites_router,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
PARALLEL_POSTS = 8
# Every insert sleeps this long in a trigger, so without serialisation all
# parallel counts run before the first insert commits.
INSERT_DELAY_SECONDS = 0.3

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class InviteCode(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


@asynccontextmanager
async def scratch_database() -> AsyncIterator[URL]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"invite_cap_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        try:
            yield make_url(POSTGRES_URL).set(database=name)
        finally:
            async with server.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        await server.dispose()


@pytest.mark.asyncio
async def test_parallel_posts_by_one_creator_cannot_pass_the_cap_together() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url, pool_size=PARALLEL_POSTS + 2, max_overflow=0)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.execute(
                    text(
                        "CREATE FUNCTION slow_invite_insert() RETURNS trigger "
                        "LANGUAGE plpgsql AS $$ BEGIN "
                        f"PERFORM pg_sleep({INSERT_DELAY_SECONDS}); RETURN NEW; "
                        "END $$"
                    )
                )
                await connection.execute(
                    text(
                        "CREATE TRIGGER slow_invite_insert BEFORE INSERT ON "
                        "invite_codes FOR EACH ROW EXECUTE FUNCTION "
                        "slow_invite_insert()"
                    )
                )
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                asuka = User(username="asuka", password_hash="unused")
                db.add(asuka)
                await db.flush()
                # One place left under the default cap of five.
                for index in range(4):
                    db.add(
                        InviteCode(code=f"WI-HELD-{index}", created_by_user_id=asuka.id)
                    )
                await db.commit()

            async def get_db() -> AsyncIterator[AsyncSession]:
                async with sessions() as db:
                    yield db

            async def get_current_user(
                x_test_user: str = Header(),
                db: AsyncSession = Depends(get_db),
            ) -> User:
                user = await db.get(User, UUID(x_test_user))
                assert user is not None
                return user

            app = FastAPI()
            app.include_router(
                create_invites_router(
                    InvitesConfig(
                        invite_model=InviteCode,
                        user_model=User,
                        get_db=get_db,
                        get_current_user=get_current_user,
                    )
                )
            )
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                timeout=30,
            ) as client:
                responses = await asyncio.gather(
                    *(
                        client.post(
                            "/invites",
                            json={},
                            headers={"X-Test-User": str(asuka.id)},
                        )
                        for _ in range(PARALLEL_POSTS)
                    )
                )

            statuses = [response.status_code for response in responses]
            async with sessions() as db:
                stored = await db.scalar(select(func.count()).select_from(InviteCode))
            # (created, refused, invites stored): one POST takes the last place.
            assert (statuses.count(200), statuses.count(409), stored) == (
                1,
                PARALLEL_POSTS - 1,
                5,
            )
        finally:
            await engine.dispose()
