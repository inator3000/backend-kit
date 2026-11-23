"""Account avatars on PostgreSQL, where two first uploads can race.

A double submit or two tabs send an account's first picture twice at once:
both must answer 200 and one row must remain, never a 500 from the primary
key. SQLite serialises writers, so only PostgreSQL shows it. Skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
user may create databases; the ``postgres-release-gate`` job sets it and
fails if the module is skipped.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import func, make_url, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.avatars import AvatarRouterConfig, create_avatar_router
from inator_backend_kit.request_body_limits import install_request_body_limits
from inator_backend_kit.testing import asgi_client
from tests.test_avatars import ALICE, Base, User, UserAvatar, form, jpeg

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
# Each insert sleeps this long in a trigger, so both requests read "no
# picture yet" before either commits.
WRITE_DELAY_SECONDS = 0.3
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@asynccontextmanager
async def scratch_database() -> AsyncIterator[str]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"avatars_{secrets.token_hex(6)}"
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


@pytest.mark.asyncio
async def test_two_first_uploads_at_once_both_answer_and_leave_one_picture() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.execute(
                    text(
                        "CREATE FUNCTION slow_avatar_write() RETURNS trigger LANGUAGE plpgsql "
                        f"AS $$ BEGIN PERFORM pg_sleep({WRITE_DELAY_SECONDS}); RETURN NEW; END $$"
                    )
                )
                await connection.execute(
                    text(
                        "CREATE TRIGGER slow_avatar_write BEFORE INSERT ON user_avatars "
                        "FOR EACH ROW EXECUTE FUNCTION slow_avatar_write()"
                    )
                )
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                db.add(User(id=ALICE, username="alice"))
                await db.commit()

            async def get_db():
                async with sessions() as db:
                    yield db

            async def current_user(x_user: str = Header(), db=Depends(get_db)):
                user = await db.get(User, UUID(x_user))
                if user is None:
                    raise HTTPException(401)
                return user

            app = FastAPI()
            install_request_body_limits(app)
            app.include_router(
                create_avatar_router(
                    AvatarRouterConfig(model=UserAvatar, get_db=get_db, get_current_user=current_user)
                ),
                prefix="/api",
            )
            async with asgi_client(app, headers={"X-User": str(ALICE)}) as http:

                async def put(width: int):
                    return await http.put(
                        "/api/auth/avatar",
                        files={"file": ("me.jpg", jpeg(width, 200), "image/jpeg")},
                        data=form(),
                    )

                answers = await asyncio.gather(put(300), put(400))
            assert [answer.status_code for answer in answers] == [200, 200], [
                answer.text for answer in answers
            ]
            async with sessions() as db:
                assert await db.scalar(select(func.count()).select_from(UserAvatar)) == 1
                stored = await db.scalar(select(UserAvatar.sha256))
            assert any(answer.json()["avatar"].endswith(stored[:16]) for answer in answers)
        finally:
            await engine.dispose()
