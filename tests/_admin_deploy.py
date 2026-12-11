"""An application wired like Thinginator: hashed invites, settings, admin,
BOOTSTRAP_CODE. Shared by the invite-format, bootstrap and admin tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import DateTime, String
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.avatars import UUIDv7UserAvatarMixin
from inator_backend_kit import (
    AdminUserFieldsMixin,
    Bootstrap,
    BrowserSessionConfig,
    CreatedAtMixin,
    InviteCodeHintMixin,
    KitSettingMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_backend_dependencies,
    setup_inator_app,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, AdminUserFieldsMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class Invite(UUIDv7InviteCodeMixin, InviteCodeHintMixin, Base):
    __tablename__ = "invite_codes"


class Setting(KitSettingMixin, Base):
    __tablename__ = "kit_settings"


class UserAvatar(UUIDv7UserAvatarMixin, Base):
    __tablename__ = "user_avatars"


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
PASSWORD = "correct horse battery"
BOOTSTRAP_CODE = "first-account-code-7d1f"


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker
    # The application's JWT-or-API-token dependency.
    token_auth: Any
    # Its create_auth_bundle(...) result.
    auth: Any = None


async def deploy(
    database_url: str,
    *,
    bootstrap_code: str | None = BOOTSTRAP_CODE,
    create_schema: bool = True,
    **bundle_options: Any,
) -> Deployment:
    """The app under ``setup_inator_app``; its lifespan runs the startup check."""

    engine = create_async_engine(database_url)
    if create_schema:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession,
    )
    options: dict[str, Any] = {
        "invite_code_prefix": "THING",
        "setting_model": Setting,
        "bootstrap": Bootstrap(code=bootstrap_code),
        # Every test client is one address; the limits are not under test.
        "registration_rate_limit_per_minute": None,
        "login_rate_limit_per_minute": 1000,
        **bundle_options,
    }
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=BrowserSessionConfig(
            cookie_path="/api/auth",
            public_origin=ORIGIN,
            session_model=BrowserSession,
        ),
        **options,
    )
    app = FastAPI()
    setup_inator_app(
        app,
        auth=bundle,
        get_db=dependencies.get_db,
        invite_model=Invite,
        log_prefix="[test]",
        static_dir="/nonexistent",
    )
    return Deployment(
        app=app,
        engine=engine,
        sessions=sessions,
        token_auth=dependencies.get_current_user,
        auth=bundle,
    )


def sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"


@asynccontextmanager
async def running(deployment: Deployment) -> AsyncIterator[None]:
    """Run the app's lifespan (startup checks) around the block."""

    async with deployment.app.router.lifespan_context(deployment.app):
        yield


def client(app: FastAPI, address: str = "203.0.113.10") -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 40000)),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def register(
    http: AsyncClient, username: str, code: str | None = None
) -> Response:
    body: dict[str, Any] = {"username": username, "password": PASSWORD}
    if code is not None:
        body["invite_code"] = code
    return await http.post("/api/auth/register", json=body)


async def login(http: AsyncClient, username: str, password: str = PASSWORD) -> Response:
    return await http.post(
        "/api/auth/login", json={"username": username, "password": password}
    )


def bearer(response: Response) -> dict[str, str]:
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def first_admin(http: AsyncClient, username: str = "jordan") -> dict[str, str]:
    """Register the bootstrap account; its Authorization header."""

    response = await register(http, username, BOOTSTRAP_CODE)
    assert response.status_code == 200, response.text
    return bearer(response)


async def invited_user(
    deployment: Deployment, admin: dict[str, str], username: str
) -> dict[str, str]:
    """An account registered from a fresh client with an admin's invite."""

    async with client(deployment.app) as http:
        created = await http.post("/api/invites", json={}, headers=admin)
        assert created.status_code == 200, created.text
    async with client(deployment.app, "203.0.113.77") as other:
        response = await register(other, username, created.json()["code"])
        assert response.status_code == 200, response.text
        return bearer(response)
