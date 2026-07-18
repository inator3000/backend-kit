from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import DateTime, Integer, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthConfig,
    SecurityConfig,
    create_auth_router,
    hash_password,
)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String, unique=True)
    password_hash: Mapped[str] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String, nullable=True)


class Invite(Base):
    __tablename__ = "invites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String, unique=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UpdateMe(BaseModel):
    email: str | None = None


class FakeResult:
    def __init__(self, value=None) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def scalars(self):
        return self

    def all(self):
        return self.value if isinstance(self.value, list) else [self.value]


class FakeSession:
    def __init__(self, results=None) -> None:
        self.added = []
        self.results = list(results or [])
        self.statements = []
        self.flush_calls = 0
        self.commit_calls = 0
        self.rollback_calls = 0
        self.refresh_calls = 0

    async def execute(self, statement):
        self.statements.append(statement)
        value = self.results.pop(0) if self.results else None
        if getattr(statement, "is_update", False) and isinstance(value, Invite):
            value.used_at = datetime.now(timezone.utc)
        return FakeResult(value)

    def add(self, value) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        self.flush_calls += 1
        for value in self.added:
            if isinstance(value, User) and value.id is None:
                value.id = 42

    async def commit(self) -> None:
        self.commit_calls += 1

    async def rollback(self) -> None:
        self.rollback_calls += 1

    async def refresh(self, _value) -> None:
        self.refresh_calls += 1


async def unused_dependency():
    raise AssertionError("dependency should be passed explicitly")


def route_endpoint(router, suffix: str, method: str):
    return next(
        route.endpoint
        for route in router.routes
        if route.path.endswith(suffix) and method in route.methods
    )


@pytest.mark.asyncio
async def test_register_hook_runs_after_user_flush_before_commit() -> None:
    db = FakeSession()
    seen = []

    async def after_register(user, session) -> None:
        assert session is db
        seen.append((user.id, session.commit_calls))

    async def me_extra(_user, _db):
        return {"workspaces": [], "default_workspace_id": None}

    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id, "username": user.username},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda user, payload: setattr(user, "email", payload.email),
        invite_model=None,
        after_register_fn=after_register,
        me_extra_fn=me_extra,
    )
    router = create_auth_router(cfg)
    register = route_endpoint(router, "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    tokens = await register(
        RegisterIn(username="asuka", password="correct horse", email="a@example.test"),
        db=db,
    )

    assert seen == [(42, 0)]
    assert db.flush_calls == 1
    assert db.commit_calls == 1
    assert db.refresh_calls == 1
    assert tokens.access_token and tokens.refresh_token


@pytest.mark.asyncio
async def test_me_extra_projection_is_merged_for_get_and_patch() -> None:
    user = User(id=8, username="misaka", password_hash="hash", email=None)
    db = FakeSession()

    async def me_extra(_user, _db):
        return {
            "workspaces": [{"id": "workspace-1", "role": "owner"}],
            "default_workspace_id": "workspace-1",
        }

    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {
            "id": current.id,
            "username": current.username,
            "email": current.email,
        },
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: setattr(current, "email", payload.email),
        invite_model=None,
        me_extra_fn=me_extra,
    )
    router = create_auth_router(cfg)
    me = route_endpoint(router, "/me", "GET")
    update_me = route_endpoint(router, "/me", "PATCH")

    current = await me(user=user, db=db)
    updated = await update_me(
        UpdateMe(email="new@example.test"),
        user=user,
        db=db,
    )

    assert current["default_workspace_id"] == "workspace-1"
    assert current["workspaces"][0]["role"] == "owner"
    assert updated["email"] == "new@example.test"
    assert updated["default_workspace_id"] == "workspace-1"


@pytest.mark.asyncio
async def test_profile_update_translates_unique_conflict_to_409() -> None:
    class DuplicateSession(FakeSession):
        async def commit(self) -> None:
            self.commit_calls += 1
            raise IntegrityError(
                "UPDATE users",
                {},
                Exception("UNIQUE constraint failed: users.email"),
            )

    user = User(id=8, username="misaka", password_hash="hash", email=None)
    db = DuplicateSession()
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id, "email": current.email},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: setattr(current, "email", payload.email),
        invite_model=None,
    )
    update_me = route_endpoint(create_auth_router(cfg), "/me", "PATCH")

    with pytest.raises(HTTPException) as exc_info:
        await update_me(
            UpdateMe(email="duplicate@example.test"),
            user=user,
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Username or email already registered"
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_register_locks_invite_and_stores_canonical_username() -> None:
    invite = Invite(id=7, code="invite", used_at=None, used_by_user_id=None)
    db = FakeSession(results=[invite, None])
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id, "username": user.username},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda user, payload: setattr(user, "email", payload.email),
        invite_model=Invite,
    )
    router = create_auth_router(cfg)
    register = route_endpoint(router, "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    await register(
        RegisterIn(
            username="  AsUkA  ",
            password="correct horse",
            invite_code="invite",
            email=None,
        ),
        db=db,
    )

    created_user = next(value for value in db.added if isinstance(value, User))
    assert created_user.username == "asuka"
    assert getattr(db.statements[0], "is_update", False)
    compiled_claim = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "invites.used_at IS NULL" in compiled_claim
    assert "invites.revoked_at IS NULL" in compiled_claim
    assert "invites.expires_at IS NULL" in compiled_claim
    assert invite.used_by_user_id == created_user.id
    assert invite.used_at is not None


@pytest.mark.asyncio
async def test_register_rolls_back_when_invite_claim_loses_race() -> None:
    db = FakeSession(results=[None])
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id, "username": user.username},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda user, payload: setattr(user, "email", payload.email),
        invite_model=Invite,
    )
    router = create_auth_router(cfg)
    register = route_endpoint(router, "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    with pytest.raises(HTTPException) as exc_info:
        await register(
            RegisterIn(
                username="asuka",
                password="correct horse",
                invite_code="already-used",
                email=None,
            ),
            db=db,
        )

    assert exc_info.value.status_code == 400
    assert db.rollback_calls == 1
    assert not db.added


@pytest.mark.asyncio
async def test_register_translates_concurrent_unique_conflict() -> None:
    class DuplicateSession(FakeSession):
        async def flush(self) -> None:
            raise IntegrityError(
                "INSERT INTO users",
                {},
                Exception("UNIQUE constraint failed: users.username"),
            )

    db = DuplicateSession()
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda user: {"id": user.id, "username": user.username},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda user, payload: setattr(user, "email", payload.email),
        invite_model=None,
    )
    router = create_auth_router(cfg)
    register = route_endpoint(router, "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    with pytest.raises(HTTPException) as exc_info:
        await register(
            RegisterIn(
                username="ASUKA",
                password="correct horse",
                email=None,
            ),
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_login_matches_legacy_whitespace_username() -> None:
    user = User(
        id=8,
        username="  LegacyUser  ",
        password_hash=hash_password("correct horse"),
        email=None,
    )
    db = FakeSession(results=[[user]])
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )
    login = route_endpoint(create_auth_router(cfg), "/login", "POST")
    tokens = await login(
        SimpleNamespace(username="legacyuser", password="correct horse"),
        db=db,
    )

    assert tokens.access_token
    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "lower(trim(users.username)) = 'legacyuser'" in compiled


@pytest.mark.asyncio
async def test_registration_revalidates_username_after_trimming() -> None:
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )
    register = route_endpoint(create_auth_router(cfg), "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    with pytest.raises(HTTPException) as exc_info:
        await register(
            RegisterIn(username=" a ", password="correct horse", email=None),
            db=FakeSession(),
        )

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_atomic_invite_claim_allows_only_one_registration(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'claim.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=Invite,
    )
    register = route_endpoint(create_auth_router(cfg), "/register", "POST")
    RegisterIn = register.__annotations__["payload"]
    try:
        async with sessions() as db:
            db.add(Invite(code="one-use"))
            await db.commit()

        async def attempt(username: str):
            async with sessions() as db:
                try:
                    return await register(
                        RegisterIn(
                            username=username,
                            password="correct horse",
                            invite_code="one-use",
                            email=None,
                        ),
                        db=db,
                    )
                except Exception as exc:
                    return exc

        outcomes = await asyncio.gather(attempt("asuka"), attempt("misaka"))
        successes = [item for item in outcomes if not isinstance(item, Exception)]
        failures = [item for item in outcomes if isinstance(item, Exception)]

        assert len(successes) == 1
        assert len(failures) == 1
        assert isinstance(failures[0], HTTPException)
        assert failures[0].status_code == 400
        async with sessions() as db:
            users = (await db.execute(select(User))).scalars().all()
            invite = (
                await db.execute(select(Invite).where(Invite.code == "one-use"))
            ).scalar_one()
        assert len(users) == 1
        assert invite.used_at is not None
        assert invite.used_by_user_id == users[0].id
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_sqlite_invite_is_not_claimed(tmp_path: Path) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'expiry.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=Invite,
    )
    register = route_endpoint(create_auth_router(cfg), "/register", "POST")
    RegisterIn = register.__annotations__["payload"]
    try:
        async with sessions() as db:
            db.add(
                Invite(
                    code="expired",
                    expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                )
            )
            await db.commit()

        async with sessions() as db:
            with pytest.raises(HTTPException) as exc_info:
                await register(
                    RegisterIn(
                        username="asuka",
                        password="correct horse",
                        invite_code="expired",
                        email=None,
                    ),
                    db=db,
                )

        assert exc_info.value.status_code == 400
        async with sessions() as db:
            invite = (
                await db.execute(select(Invite).where(Invite.code == "expired"))
            ).scalar_one()
        assert invite.used_at is None
    finally:
        await engine.dispose()
