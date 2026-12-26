"""A lost refresh answer: the page reloaded before the browser had the new
cookie, so the next refresh sends the token the server has just replaced.

``BrowserSessionConfig.refresh_reuse_grace`` answers that with the same
successor for a few seconds. Outside it, and for any older token, a replay
still ends the whole session.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.auth import AuthConfig, BrowserSessionConfig, create_auth_router
from inator_backend_kit.security import SecurityConfig

from test_auth_workspace_hooks import Base, BrowserSession, UpdateMe, User, unused_dependency

pytestmark = pytest.mark.asyncio

COOKIE = "inator_refresh_token"
GRACE = timedelta(seconds=10)


@asynccontextmanager
async def signed_in(tmp_path, *, grace: timedelta = GRACE):
    """``(refresh, sessions, first token)`` of one signed-in browser."""

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'grace.db'}", connect_args={"timeout": 20}
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(create_auth_router(AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            cookie_path="/auth", public_origin="https://spa.test",
            session_model=BrowserSession, refresh_reuse_grace=grace,
        ),
    )))

    def client(**options):
        return AsyncClient(
            transport=ASGITransport(app=app), base_url="https://api.test",
            headers={"Origin": "https://spa.test"}, **options,
        )

    async def refresh(token: str) -> tuple[int, str | None]:
        """The answer's status and the refresh token it sets."""

        async with client() as http:
            http.cookies.set(COOKIE, token, domain="api.test", path="/auth")
            response = await http.post("/auth/refresh")
            return response.status_code, response.cookies.get(COOKIE)

    try:
        async with client() as http:
            registered = await http.post(
                "/auth/register",
                json={"username": "reloads", "password": "correct horse", "email": None},
            )
            assert registered.status_code == 200
            first = http.cookies.get(COOKIE)
        yield refresh, sessions, first
    finally:
        await engine.dispose()


async def _last_refresh_was(sessions, ago: timedelta) -> None:
    async with sessions() as db:
        await db.execute(
            update(BrowserSession).values(updated_at=datetime.now(timezone.utc) - ago)
        )
        await db.commit()


async def _revoked(sessions) -> bool:
    async with sessions() as db:
        return (await db.execute(select(BrowserSession.revoked_at))).scalar_one() is not None


async def test_a_reload_that_lost_the_new_cookie_stays_signed_in(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        assert (await refresh(first))[0] == 200  # the answer the browser never got
        status, token = await refresh(first)
        assert status == 200
        # The session goes on from there, and again after another lost answer.
        assert (await refresh(token))[0] == 200
        status, token = await refresh(token)
        assert status == 200
        assert (await refresh(token))[0] == 200
        assert not await _revoked(sessions)


async def test_two_tabs_refreshing_at_once_share_one_successor(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        answers = await asyncio.gather(refresh(first), refresh(first), refresh(first))
        assert [status for status, _token in answers] == [200, 200, 200]
        # Whichever cookie the browser kept, it is the current one.
        for _status, token in answers[:1]:
            assert (await refresh(token))[0] == 200
        assert not await _revoked(sessions)


async def test_a_replay_after_the_grace_ends_the_session(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        _status, token = await refresh(first)
        await _last_refresh_was(sessions, GRACE + timedelta(seconds=1))
        assert (await refresh(first))[0] == 401
        assert await _revoked(sessions)
        assert (await refresh(token))[0] == 401


async def test_the_grace_does_not_grow_with_each_replay(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        await refresh(first)
        await _last_refresh_was(sessions, GRACE - timedelta(seconds=2))
        before = await _updated_at(sessions)
        assert (await refresh(first))[0] == 200
        assert await _updated_at(sessions) == before


async def _updated_at(sessions) -> datetime:
    async with sessions() as db:
        return (await db.execute(select(BrowserSession.updated_at))).scalar_one()


async def test_a_token_two_generations_old_ends_the_session_within_the_grace(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        _status, second = await refresh(first)
        assert (await refresh(second))[0] == 200
        assert (await refresh(first))[0] == 401
        assert await _revoked(sessions)


async def test_a_signed_out_session_has_no_grace(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        await refresh(first)
        async with sessions() as db:
            await db.execute(update(BrowserSession).values(revoked_at=datetime.now(timezone.utc)))
            await db.commit()
        await _last_refresh_was(sessions, timedelta(0))
        assert (await refresh(first))[0] == 401


async def test_the_grace_does_not_outlive_the_session(tmp_path):
    async with signed_in(tmp_path) as (refresh, sessions, first):
        await refresh(first)
        now = datetime.now(timezone.utc)
        async with sessions() as db:
            await db.execute(
                update(BrowserSession).values(expires_at=now - timedelta(seconds=1), updated_at=now)
            )
            await db.commit()
        assert (await refresh(first))[0] == 401


async def test_without_the_setting_a_replay_ends_the_session_at_once(tmp_path):
    async with signed_in(tmp_path, grace=timedelta(0)) as (refresh, sessions, first):
        assert (await refresh(first))[0] == 200
        assert (await refresh(first))[0] == 401
        assert await _revoked(sessions)


async def test_the_grace_is_at_most_a_minute_and_never_negative():
    for grace in (timedelta(seconds=-1), timedelta(seconds=61)):
        with pytest.raises(ValueError, match="refresh_reuse_grace"):
            BrowserSessionConfig(refresh_reuse_grace=grace)
