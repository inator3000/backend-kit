"""An install that already has users starts on 1.10.0 without BOOTSTRAP_CODE.

Every application on 1.9.0 has accounts, and none sets the variable. Left as
it is, such an application keeps the 1.9.0 behaviour: it starts, seeds no
second invite, and its invite codes stay plaintext. Opting in to
``bootstrap_from_env()`` later must not stop it either, because the check only
refuses an install with no user.
"""

from __future__ import annotations

import warnings
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from fastapi import FastAPI
from sqlalchemy import DateTime, String, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from _admin_deploy import (
    ORIGIN,
    SECRET,
    Invite,
    bearer,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    register,
    running,
    sqlite_url,
)
from inator_backend_kit import (
    BOOTSTRAP_CODE_ENV,
    BrowserSessionConfig,
    CreatedAtMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    bootstrap_from_env,
    create_auth_bundle,
    create_backend_dependencies,
    setup_inator_app,
    uuid7_foreign_key,
)


class LegacyBase(DeclarativeBase):
    pass


class LegacyUser(UUIDv7AuthUserMixin, LegacyBase):
    __tablename__ = "users"


class LegacySession(UUIDv7BrowserSessionMixin, LegacyBase):
    __tablename__ = "browser_sessions"


class LegacyInvite(UUIDv7InviteCodeMixin, LegacyBase):
    __tablename__ = "invites"


class LegacyApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, LegacyBase):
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


def legacy_app(engine) -> tuple[FastAPI, async_sessionmaker]:
    """An application wired exactly as on 1.9.0: no new option, no new mixin."""
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=LegacyUser,
        token_model=LegacyApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=LegacySession,
    )
    bundle = create_auth_bundle(
        user_model=LegacyUser,
        invite_model=LegacyInvite,
        token_model=LegacyApiToken,
        dependencies=dependencies,
        token_prefix="legacy_",
        browser_session=BrowserSessionConfig(
            cookie_path="/api/auth",
            public_origin=ORIGIN,
            session_model=LegacySession,
        ),
        registration_rate_limit_per_minute=None,
    )
    app = FastAPI()
    setup_inator_app(
        app,
        auth=bundle,
        get_db=dependencies.get_db,
        invite_model=LegacyInvite,
        log_prefix="[legacy]",
        static_dir="/nonexistent",
    )
    return app, sessions


def lifespan(app: FastAPI):
    """Run the app's startup and shutdown around the block."""
    return app.router.lifespan_context(app)


async def invite_count(sessions: async_sessionmaker) -> int:
    async with sessions() as db:
        return await db.scalar(select(func.count()).select_from(LegacyInvite))


@pytest.mark.asyncio
async def test_a_legacy_install_with_users_restarts_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BOOTSTRAP_CODE_ENV, raising=False)
    engine = create_async_engine(sqlite_url(tmp_path))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(LegacyBase.metadata.create_all)

        # The install as 1.9.0 left it: the seeded invite, redeemed.
        app, sessions = legacy_app(engine)
        async with lifespan(app):
            async with sessions() as db:
                seeded = (await db.scalars(select(LegacyInvite.code))).one()
            async with client(app) as http:
                assert (await register(http, "jordan", seeded)).status_code == 200

        # The upgrade restarts it with no BOOTSTRAP_CODE in the environment.
        app, sessions = legacy_app(engine)
        with warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            async with lifespan(app):
                assert await invite_count(sessions) == 1
                async with client(app) as http:
                    signed_in = await login(http, "jordan")
                    assert signed_in.status_code == 200
                    created = await http.post(
                        "/api/invites", json={}, headers=bearer(signed_in)
                    )
                    listed = await http.get("/api/invites", headers=bearer(signed_in))
                async with client(app, "203.0.113.40") as guest:
                    joined = await register(guest, "sam", created.json()["code"])

        assert created.status_code == 200, created.text
        code = created.json()["code"]
        assert code.startswith("WI-")
        assert code in [invite["code"] for invite in listed.json()]
        async with sessions() as db:
            assert code in (await db.scalars(select(LegacyInvite.code))).all()
        assert joined.status_code == 200, joined.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_opting_in_with_users_and_no_code_still_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await deploy(sqlite_url(tmp_path))
    try:
        async with running(first), client(first.app) as http:
            admin = await first_admin(http)
            await invited_user(first, admin, "sam")
    finally:
        await first.engine.dispose()

    monkeypatch.delenv(BOOTSTRAP_CODE_ENV, raising=False)
    restarted = await deploy(
        sqlite_url(tmp_path), create_schema=False, bootstrap=bootstrap_from_env()
    )
    try:
        async with running(restarted), client(restarted.app) as http:
            signed_in = await login(http, "sam")
            mode = (await http.get("/api/auth/registration")).json()
        async with restarted.sessions() as db:
            invites = await db.scalar(select(func.count()).select_from(Invite))

        assert signed_in.status_code == 200, signed_in.text
        assert mode["mode"] == "invite"
        assert invites == 1
    finally:
        await restarted.engine.dispose()

