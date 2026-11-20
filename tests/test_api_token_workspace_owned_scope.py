"""A workspace-owned API token works under the workspace statement scope.

The kit declares a token model on ``WorkspaceOwnedMixin`` supported. With the
statement scope failing closed, every ``X-API-Token`` request answered 500
(the lookup by hash ran in a session with no workspace yet), the admin's
user list answered 500, and disabling the account answered 500 and disabled
nothing. With sessions bound to one
workspace, a token of another workspace was "invalid" and disabling deleted
only the bound workspace's tokens, so the rest worked again after enabling.
The lookup by hash, the last use and the deletion are about the account,
not a workspace.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import UUID
import bcrypt
from fastapi import Depends, FastAPI
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, String, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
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
    WorkspaceMixin,
    WorkspaceOwnedMixin,
    create_auth_bundle,
    create_backend_dependencies,
    hash_token,
    install_workspace_statement_scope,
    remove_workspace_statement_scope,
    setup_inator_app,
    uuid7,
    uuid7_foreign_key,
)
from inator_backend_kit.audit import WORKSPACE_ID_INFO_KEY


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
HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()
A, B = uuid7(), uuid7()


async def _scenario(tmp_path: Path, *, require_workspace: bool, info: dict) -> dict:
    class ScopedSession(Session):
        pass

    listener = install_workspace_statement_scope(
        ScopedSession, models=Base, require_workspace=require_workspace
    )
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    seen: dict = {}
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        seed = async_sessionmaker(engine, expire_on_commit=False)
        async with seed() as db:
            admin = User(username="misaka", password_hash=HASH, is_admin=True)
            victim = User(username="victim", password_hash=HASH)
            db.add_all(
                [admin, victim, Workspace(id=A, name="a"), Workspace(id=B, name="b")]
            )
            await db.flush()
            for workspace in (A, B):
                db.add(
                    ApiToken(
                        user_id=victim.id,
                        workspace_id=workspace,
                        name="cli",
                        prefix="t_",
                        last4="0000",
                        token_hash=hash_token(f"t_{workspace}"),
                    )
                )
            await db.commit()
            victim_id = victim.id
        sessions = async_sessionmaker(
            engine, expire_on_commit=False, sync_session_class=ScopedSession, info=info
        )
        deps = create_backend_dependencies(
            user_model=User,
            token_model=ApiToken,
            session_factory=sessions,
            security=SecurityConfig(secret="x" * 40),
            browser_session_model=BrowserSession,
        )

        async def no_workspace():
            raise AssertionError("not used")

        bundle = create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=deps,
            token_prefix="t_",
            get_current_workspace=no_workspace,
            setting_model=Setting,
            bootstrap=Bootstrap(code="zzzzzzzzzzzz"),
            browser_session=BrowserSessionConfig(
                cookie_path="/api/auth",
                public_origin=ORIGIN,
                session_model=BrowserSession,
            ),
        )
        app = FastAPI()

        @app.get("/api/notes")
        async def notes(user=Depends(deps.get_current_user)):
            return {"owner": user.username}

        setup_inator_app(
            app,
            auth=bundle,
            get_db=deps.get_db,
            invite_model=Invite,
            log_prefix="[t]",
            static_dir="/nonexistent",
        )
        async with app.router.lifespan_context(app):
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(
                transport=transport,
                base_url="https://api.test",
                headers={"Origin": ORIGIN},
            ) as http:
                for workspace, name in ((A, "A"), (B, "B")):
                    answer = await http.get(
                        "/api/notes", headers={"X-API-Token": f"t_{workspace}"}
                    )
                    seen[f"token {name}"] = answer.status_code
                login = await http.post(
                    "/api/auth/login", json={"username": "misaka", "password": PASSWORD}
                )
                auth = {"Authorization": f"Bearer {login.json()['access_token']}"}
                seen["admin list"] = (
                    await http.get("/api/admin/users", headers=auth)
                ).status_code
                answer = await http.post(
                    f"/api/admin/users/{victim_id}/disable", headers=auth
                )
                seen["disable"] = answer.status_code
        async with seed() as db:
            seen["tokens left"] = await db.scalar(
                select(func.count())
                .select_from(ApiToken)
                .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
            )
            seen["disabled"] = (
                await db.scalar(
                    select(User.disabled_at).where(User.username == "victim")
                )
            ) is not None
    finally:
        remove_workspace_statement_scope(listener, ScopedSession)
        await engine.dispose()
    return seen


EXPECTED = {
    "token A": 200,
    "token B": 200,
    "admin list": 200,
    "disable": 200,
    "tokens left": 0,
    "disabled": True,
}


@pytest.mark.asyncio
async def test_a_fail_closed_scope_lets_tokens_in_and_disable_end_them(
    tmp_path: Path,
) -> None:
    assert await _scenario(tmp_path, require_workspace=True, info={}) == EXPECTED


@pytest.mark.asyncio
async def test_sessions_bound_to_one_workspace_reach_every_token_of_the_account(
    tmp_path: Path,
) -> None:
    seen = await _scenario(
        tmp_path, require_workspace=False, info={WORKSPACE_ID_INFO_KEY: A}
    )
    assert seen == EXPECTED
