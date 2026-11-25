"""Date and time preferences on PostgreSQL, where two first changes can race.

A browser reports its zone while the account picks a format in another tab:
both PATCHes find no row and insert. Both must answer 200 and one row must
hold both changes, never a 500 from the primary key. SQLite serialises
writers, so only PostgreSQL shows it. Skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL is set (see test_avatars_postgres).
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.preferences import PreferencesRouterConfig, create_preferences_router
from inator_backend_kit.testing import asgi_client
from tests.test_avatars_postgres import POSTGRES_URL, scratch_database
from tests.test_preferences import ALICE, Base, User, UserPreferences

WRITE_DELAY_SECONDS = 0.3

pytestmark = pytest.mark.skipif(not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set")


@pytest.mark.asyncio
async def test_two_first_changes_at_once_both_answer_and_both_are_kept() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.execute(text(
                    "CREATE FUNCTION slow_preferences_write() RETURNS trigger LANGUAGE plpgsql "
                    f"AS $$ BEGIN PERFORM pg_sleep({WRITE_DELAY_SECONDS}); RETURN NEW; END $$"
                ))
                await connection.execute(text(
                    "CREATE TRIGGER slow_preferences_write BEFORE INSERT ON user_preferences "
                    "FOR EACH ROW EXECUTE FUNCTION slow_preferences_write()"
                ))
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
            app.include_router(
                create_preferences_router(PreferencesRouterConfig(
                    model=UserPreferences, get_db=get_db, get_current_user=current_user,
                )),
                prefix="/api",
            )
            async with asgi_client(app, headers={"X-User": str(ALICE)}) as http:
                answers = await asyncio.gather(
                    http.patch("/api/auth/preferences", json={"date_format": "iso"}),
                    http.patch("/api/auth/preferences", json={"detected_time_zone": "Europe/Kyiv"}),
                )
            assert [answer.status_code for answer in answers] == [200, 200], [answer.text for answer in answers]
            async with sessions() as db:
                assert await db.scalar(select(func.count()).select_from(UserPreferences)) == 1
                row = (await db.execute(select(UserPreferences))).scalar_one()
            assert (row.date_format, row.detected_time_zone) == ("iso", "Europe/Kyiv")
        finally:
            await engine.dispose()
