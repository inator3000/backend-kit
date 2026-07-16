from __future__ import annotations

import pytest
from pydantic import BaseModel
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import AuthConfig, SecurityConfig, create_auth_router


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String)
    password_hash: Mapped[str] = mapped_column(String)
    email: Mapped[str | None] = mapped_column(String, nullable=True)


class UpdateMe(BaseModel):
    email: str | None = None


class FakeResult:
    def scalar_one_or_none(self):
        return None


class FakeSession:
    def __init__(self) -> None:
        self.added = []
        self.flush_calls = 0
        self.commit_calls = 0
        self.refresh_calls = 0

    async def execute(self, _statement):
        return FakeResult()

    def add(self, value) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        self.flush_calls += 1
        for value in self.added:
            if isinstance(value, User) and value.id is None:
                value.id = 42

    async def commit(self) -> None:
        self.commit_calls += 1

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
