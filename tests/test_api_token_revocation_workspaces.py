"""Revoking an account's API tokens reaches every workspace it has tokens in.

An application may make its token model workspace-owned and install the
workspace statement scope. The revocation is about the account, not the
request's workspace, so neither a session bound to one workspace nor a
fail-closed scope in an unbound session may narrow or refuse it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from uuid import UUID

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, String, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    BrowserSessionConfig,
    CreatedAtMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    WorkspaceMixin,
    WorkspaceOwnedMixin,
    create_auth_bundle,
    create_backend_dependencies,
    hash_token,
    install_workspace_statement_scope,
    remove_workspace_statement_scope,
    uuid7,
    uuid7_foreign_key,
)
from inator_backend_kit.audit import WORKSPACE_ID_INFO_KEY


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class Invite(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class Workspace(WorkspaceMixin, Base):
    __tablename__ = "workspaces"


class ApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, WorkspaceOwnedMixin, Base):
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


ORIGIN = "https://spa.test"
PASSWORD = "correct horse"
PASSWORD_HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()


@pytest.fixture
def scoped_session_class(request: pytest.FixtureRequest) -> Iterator[type[Session]]:
    class ScopedSession(Session):
        pass

    listener = install_workspace_statement_scope(
        ScopedSession, models=Base, require_workspace=request.param
    )
    try:
        yield ScopedSession
    finally:
        remove_workspace_statement_scope(listener, ScopedSession)


async def tokens_router_is_not_served() -> None:
    raise AssertionError("only the auth router is mounted")


async def tokens_left(sessions: async_sessionmaker) -> int:
    async with sessions() as db:
        return await db.scalar(
            select(func.count())
            .select_from(ApiToken)
            .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scoped_session_class", "session_info"),
    [
        # A fail-closed scope, and auth requests that never bind a workspace.
        (True, {}),
        # An application that binds every request session to a workspace.
        (False, {WORKSPACE_ID_INFO_KEY: WORKSPACE_A}),
    ],
    ids=["fail-closed-unbound", "bound-to-one-workspace"],
    indirect=["scoped_session_class"],
)
@pytest.mark.parametrize(
    "option", ["token_revoked_on_revoke_all", "token_revoked_on_password_change"]
)
async def test_tokens_in_every_workspace_are_revoked(
    tmp_path: Path,
    scoped_session_class: type[Session],
    session_info: dict,
    option: str,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        seed = async_sessionmaker(engine, expire_on_commit=False)
        async with seed() as db:
            user = User(username="casey", password_hash=PASSWORD_HASH)
            db.add_all(
                [
                    user,
                    Workspace(id=WORKSPACE_A, name="a"),
                    Workspace(id=WORKSPACE_B, name="b"),
                ]
            )
            await db.flush()
            for workspace_id in (WORKSPACE_A, WORKSPACE_B):
                db.add(
                    ApiToken(
                        user_id=user.id,
                        workspace_id=workspace_id,
                        name="cli",
                        prefix="test_",
                        last4="0000",
                        token_hash=hash_token(f"test_{workspace_id}"),
                    )
                )
            await db.commit()

        sessions = async_sessionmaker(
            engine,
            expire_on_commit=False,
            sync_session_class=scoped_session_class,
            info=session_info,
        )
        dependencies = create_backend_dependencies(
            user_model=User,
            token_model=ApiToken,
            session_factory=sessions,
            security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes"),
            browser_session_model=BrowserSession,
        )
        bundle = create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=dependencies,
            token_prefix="test_",
            get_current_workspace=tokens_router_is_not_served,
            browser_session=BrowserSessionConfig(
                cookie_path="/auth",
                public_origin=ORIGIN,
                session_model=BrowserSession,
            ),
            **{option: True},
        )
        app = FastAPI()
        app.include_router(bundle.auth_router)

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": ORIGIN},
        ) as tab:
            signed_in = await tab.post(
                "/auth/login", json={"username": "casey", "password": PASSWORD}
            )
            assert signed_in.status_code == 200, signed_in.text
            bearer = {"Authorization": f"Bearer {signed_in.json()['access_token']}"}
            if option == "token_revoked_on_revoke_all":
                response = await tab.post("/auth/revoke-all", headers=bearer)
                assert response.status_code == 200, response.text
            else:
                response = await tab.post(
                    "/auth/password",
                    json={"current_password": PASSWORD, "new_password": "new horse"},
                    headers=bearer,
                )
                assert response.status_code == 204, response.text

        assert await tokens_left(seed) == 0
    finally:
        await engine.dispose()
