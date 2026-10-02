"""Redeeming invite codes at ``POST /auth/register``, wired like the apps.

The apps build their routers with ``create_auth_bundle`` and browser
sessions; every request comes from a peer address, which the per-client
limits key on.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import DateTime, String, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    BrowserSessionConfig,
    CreatedAtMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_backend_dependencies,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class Invite(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class ApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "api_tokens"

    user_id: Mapped[UUID] = uuid7_foreign_key("users.id", ondelete="CASCADE")
    name: Mapped[str] = mapped_column(String(128))
    prefix: Mapped[str] = mapped_column(String(8))
    last4: Mapped[str] = mapped_column(String(8))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


SECRET = "test-secret-that-is-at-least-32-bytes-long"
ORIGIN = "https://spa.test"
PASSWORD = "correct horse"
# Letters and digits that cannot be misread: no 0/O, no 1/I.
UNAMBIGUOUS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker


async def deploy(tmp_path: Path, **bundle_options) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'invites.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            public_origin=ORIGIN,
            session_model=BrowserSession,
        ),
        **bundle_options,
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(bundle.invites_router)
    return Deployment(app=app, engine=engine, sessions=sessions)


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path)
    try:
        yield deployed
    finally:
        await deployed.engine.dispose()


def peer(app: FastAPI, address: str = "203.0.113.10") -> AsyncClient:
    """One client machine: its own address, cookie jar and the SPA's Origin."""
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 40000)),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def add_invite(deployment: Deployment, code: str) -> None:
    async with deployment.sessions() as db:
        db.add(Invite(code=code))
        await db.commit()


async def register(client: AsyncClient, code: str, username: str) -> Response:
    return await client.post(
        "/auth/register",
        json={"username": username, "password": PASSWORD, "invite_code": code},
    )


async def invite_used_by(deployment: Deployment, code: str) -> UUID | None:
    async with deployment.sessions() as db:
        return (
            await db.execute(select(Invite.used_by_user_id).where(Invite.code == code))
        ).scalar_one()


@pytest.mark.asyncio
async def test_a_code_in_the_old_short_format_still_redeems(
    deployment: Deployment,
) -> None:
    await add_invite(deployment, "WI-7HX9-AS")

    async with peer(deployment.app) as client:
        response = await register(client, "WI-7HX9-AS", "asuka")

    assert response.status_code == 200, response.text
    assert await invite_used_by(deployment, "WI-7HX9-AS") is not None


@pytest.mark.asyncio
async def test_a_new_code_carries_sixty_bits_and_redeems(
    deployment: Deployment,
) -> None:
    await add_invite(deployment, "WI-7HX9-AS")
    async with peer(deployment.app, "203.0.113.1") as inviter:
        signed_up = await register(inviter, "WI-7HX9-AS", "asuka")
        token = signed_up.json()["access_token"]
        created = await inviter.post(
            "/invites",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert created.status_code == 200, created.text
    code = created.json()["code"]

    # Twelve characters of a 32-letter alphabet are 60 bits, grouped by four.
    letter = f"[{UNAMBIGUOUS}]"
    assert re.fullmatch(rf"WI-{letter}{{4}}-{letter}{{4}}-{letter}{{4}}", code), code

    async with peer(deployment.app, "203.0.113.2") as invitee:
        redeemed = await register(invitee, code, "misaka")
    assert redeemed.status_code == 200, redeemed.text
    assert await invite_used_by(deployment, code) is not None

