"""Login does not tell which usernames exist by how long it takes."""

from __future__ import annotations

import asyncio
import statistics
from time import perf_counter

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import Integer, String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import AuthConfig, SecurityConfig, create_auth_router
from inator_backend_kit.security import hash_password


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)


class UpdateMe(BaseModel):
    pass


async def _unused():
    raise AssertionError("not called")


def test_an_unknown_username_takes_as_long_as_a_wrong_password() -> None:
    async def scenario() -> tuple[list[float], list[float], set[tuple[int, str]]]:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add(User(username="alice", password_hash=hash_password("right-1")))
            await db.commit()

        async def get_db():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(
            create_auth_router(
                AuthConfig(
                    user_model=User,
                    get_db=get_db,
                    get_current_user=_unused,
                    security=SecurityConfig(
                        secret="test-secret-that-is-at-least-32-bytes-long"
                    ),
                    user_out_fn=lambda user: {"id": user.id},
                    update_me_schema=UpdateMe,
                    apply_update_fn=lambda _user, _payload: None,
                    invite_model=None,
                    login_rate_limit_per_minute=None,
                )
            ),
            prefix="/api",
        )
        statuses: set[tuple[int, str]] = set()

        async def login_seconds(client: AsyncClient, username: str) -> float:
            started = perf_counter()
            response = await client.post(
                "/api/auth/login",
                json={"username": username, "password": "wrong-password-1"},
            )
            statuses.add((response.status_code, response.text))
            return perf_counter() - started

        known: list[float] = []
        unknown: list[float] = []
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://t") as client:
            # Warm both paths once (first-use setup is not what is measured).
            await login_seconds(client, "alice")
            await login_seconds(client, "nobody")
            for index in range(3):
                known.append(await login_seconds(client, "alice"))
                unknown.append(await login_seconds(client, f"nobody{index}"))
        await engine.dispose()
        return known, unknown, statuses

    known, unknown, statuses = asyncio.run(scenario())

    # One answer for both, so only the timing could differ.
    assert statuses == {
        (
            401,
            '{"detail":{"code":"invalid_credentials","message":"Invalid credentials"}}',
        )
    }
    # Before the fix an unknown name answered about 100x faster. Half of the
    # known-user time leaves room for a loaded runner without letting the
    # skipped bcrypt verification through.
    assert statistics.median(unknown) >= 0.5 * statistics.median(known), (
        known,
        unknown,
    )
