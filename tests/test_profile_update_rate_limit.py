"""PATCH /auth/me cannot list other accounts faster than the login form."""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import Integer, String, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import AuthConfig, SecurityConfig, create_auth_router


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)


class UpdateMe(BaseModel):
    email: str | None = None


def test_email_conflict_probes_spend_the_login_budget() -> None:
    async def scenario() -> list[int]:
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add_all(
                [
                    User(username="eve", password_hash="x", email="eve@t"),
                    User(username="bob", password_hash="x", email="bob@t"),
                ]
            )
            await db.commit()

        async def get_db():
            async with sessions() as db:
                yield db

        async def current_user():
            async with sessions() as db:
                return await db.scalar(select(User).where(User.username == "eve"))

        def apply_update(user, payload):
            user.email = payload.email

        app = FastAPI()
        app.include_router(
            create_auth_router(
                AuthConfig(
                    user_model=User,
                    get_db=get_db,
                    get_current_user=current_user,
                    security=SecurityConfig(
                        secret="test-secret-that-is-at-least-32-bytes-long"
                    ),
                    user_out_fn=lambda user: {"id": user.id, "email": user.email},
                    update_me_schema=UpdateMe,
                    apply_update_fn=apply_update,
                    invite_model=None,
                    login_rate_limit_per_minute=3,
                )
            ),
            prefix="/api",
        )
        statuses = []
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://t") as client:
            for candidate in ("bob@t", "carol@t", "dave@t", "frank@t", "bob@t"):
                response = await client.patch(
                    "/api/auth/me", json={"email": candidate}
                )
                statuses.append(response.status_code)
        await engine.dispose()
        return statuses

    # bob@t is taken (409); the next two are free (200); from the fourth
    # attempt on the budget of three per minute is spent.
    assert asyncio.run(scenario()) == [409, 200, 200, 429, 429]
