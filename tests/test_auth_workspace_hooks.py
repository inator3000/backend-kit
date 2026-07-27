from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import inator_backend_kit.auth as auth_module
import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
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
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    used_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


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


def registration_request(host: str = "127.0.0.1") -> Request:
    return Request(
        {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/auth/register",
            "raw_path": b"/auth/register",
            "query_string": b"",
            "headers": [],
            "client": (host, 12345),
            "server": ("test", 80),
        }
    )


def registration_limiter_app(
    db: FakeSession,
    *,
    limit: int | None,
    max_clients: int = 4096,
) -> FastAPI:
    async def get_db():
        yield db

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=Invite,
        registration_rate_limit_per_minute=limit,
        registration_rate_limit_max_clients=max_clients,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))
    return app


def invalid_invite_payload(username: str = "asuka") -> dict[str, object]:
    return {
        "username": username,
        "password": "correct horse",
        "invite_code": "not-an-invite",
        "email": None,
    }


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
        request=registration_request(),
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
        apply_update_fn=lambda current, payload: setattr(
            current, "email", payload.email
        ),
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
        apply_update_fn=lambda current, payload: setattr(
            current, "email", payload.email
        ),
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
async def test_register_prechecks_then_atomically_claims_invite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invite = Invite(id=7, code="invite", used_at=None, used_by_user_id=None)
    db = FakeSession(results=["invite", invite, None])
    hash_calls = []

    def fake_hash(password: str) -> str:
        assert db.rollback_calls == 1
        hash_calls.append(password)
        return "password-hash"

    monkeypatch.setattr(auth_module, "hash_password", fake_hash)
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
        request=registration_request(),
        db=db,
    )

    created_user = next(value for value in db.added if isinstance(value, User))
    assert created_user.username == "asuka"
    assert created_user.password_hash == "password-hash"
    assert hash_calls == ["correct horse"]
    assert not getattr(db.statements[0], "is_update", False)
    assert getattr(db.statements[1], "is_update", False)
    compiled_claim = str(
        db.statements[1].compile(compile_kwargs={"literal_binds": True})
    )
    assert "invites.used_at IS NULL" in compiled_claim
    assert "invites.revoked_at IS NULL" in compiled_claim
    assert "invites.expires_at IS NULL" in compiled_claim
    assert invite.used_by_user_id == created_user.id
    assert invite.used_at is not None


@pytest.mark.asyncio
async def test_register_rolls_back_when_invite_claim_loses_race() -> None:
    db = FakeSession(results=["already-used", None])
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
            request=registration_request(),
            db=db,
        )

    assert exc_info.value.status_code == 400
    assert db.rollback_calls == 2
    assert not db.added


@pytest.mark.asyncio
async def test_invalid_invite_is_rejected_before_bcrypt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_hash(_password: str) -> str:
        raise AssertionError("invalid invite must not consume a bcrypt hash")

    monkeypatch.setattr(auth_module, "hash_password", unexpected_hash)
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
    register = route_endpoint(create_auth_router(cfg), "/register", "POST")
    RegisterIn = register.__annotations__["payload"]

    with pytest.raises(HTTPException) as exc_info:
        await register(
            RegisterIn(
                username="asuka",
                password="correct horse",
                invite_code="not-an-invite",
                email=None,
            ),
            request=registration_request(),
            db=db,
        )

    assert exc_info.value.status_code == 400
    assert db.rollback_calls == 1
    assert len(db.statements) == 1
    assert not getattr(db.statements[0], "is_update", False)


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
            request=registration_request(),
            db=db,
        )

    assert exc_info.value.status_code == 409
    assert db.rollback_calls == 1


@pytest.mark.asyncio
async def test_login_matches_legacy_whitespace_username() -> None:
    user = User(
        id=8,
        username="  Legacy/User  ",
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
        SimpleNamespace(username="legacy/user", password="correct horse"),
        request=registration_request(),
        db=db,
    )

    assert tokens.access_token
    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "lower(trim(users.username)) = 'legacy/user'" in compiled


def test_registration_schema_canonicalizes_and_rejects_unsafe_usernames() -> None:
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

    payload = RegisterIn(
        username="  AsUkA.02  ",
        password="correct horse",
        email=None,
    )
    assert payload.username == "asuka.02"

    for username in (
        " a ",
        "/asuka",
        "asuka/",
        "asuka?admin",
        "asuka#fragment",
        "asuka%2Fadmin",
        ".asuka",
        "asuka-",
        "アスカ",
    ):
        with pytest.raises(ValidationError):
            RegisterIn(username=username, password="correct horse", email=None)

    username_schema = RegisterIn.model_json_schema()["properties"]["username"]
    assert username_schema["pattern"] == auth_module.USERNAME_PATTERN
    assert username_schema["maxLength"] == 64


def test_registration_schema_enforces_bcrypt_utf8_byte_limit() -> None:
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

    assert (
        RegisterIn(
            username="asuka",
            password="a" * 72,
            email=None,
        ).password
        == "a" * 72
    )
    assert (
        RegisterIn(
            username="asuka",
            password="🔥" * 18,
            email=None,
        ).password
        == "🔥" * 18
    )

    for password in ("a" * 73, "🔥" * 19):
        with pytest.raises(ValidationError) as exc_info:
            RegisterIn(username="asuka", password=password, email=None)
        assert "72 UTF-8 bytes" in str(
            exc_info.value
        ) or "at most 72 characters" in str(exc_info.value)


def test_registration_schema_matches_email_database_length() -> None:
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

    assert (
        len(
            RegisterIn(
                username="asuka",
                password="correct horse",
                email="a" * 255,
            ).email
        )
        == 255
    )
    with pytest.raises(ValidationError):
        RegisterIn(
            username="asuka",
            password="correct horse",
            email="a" * 256,
        )
    email_schema = RegisterIn.model_json_schema()["properties"]["email"]
    assert email_schema["anyOf"][0]["maxLength"] == 255


@pytest.mark.asyncio
async def test_registration_contract_returns_422_for_invalid_credentials() -> None:
    async def get_db():
        yield FakeSession()

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        password_response = await client.post(
            "/auth/register",
            json={
                "username": "asuka",
                "password": "🔥" * 19,
                "email": None,
            },
        )
        username_response = await client.post(
            "/auth/register",
            json={
                "username": "asuka/admin",
                "password": "correct horse",
                "email": None,
            },
        )

    assert password_response.status_code == 422
    assert password_response.json()["detail"][0]["loc"] == ["body", "password"]
    assert username_response.status_code == 422
    assert username_response.json()["detail"][0]["loc"] == ["body", "username"]


@pytest.mark.asyncio
async def test_registration_rate_limit_rejects_before_invite_lookup_and_bcrypt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeSession(
        results=[
            "invite",
            Invite(id=1, code="invite"),
            None,
            "invite",
            Invite(id=2, code="invite"),
            None,
        ]
    )
    hash_calls = []
    monkeypatch.setattr(
        auth_module,
        "hash_password",
        lambda password: hash_calls.append(password) or "password-hash",
    )
    app = registration_limiter_app(db, limit=2)

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.10", 12345)),
        base_url="http://test",
    ) as client:
        responses = [
            await client.post(
                "/auth/register",
                json={
                    **invalid_invite_payload(f"user-{index}"),
                    "invite_code": "invite",
                },
            )
            for index in range(3)
        ]

    assert [response.status_code for response in responses] == [200, 200, 429]
    assert responses[-1].headers["retry-after"] == "60"
    assert responses[-1].json()["detail"] == "Too many registration attempts"
    assert len(db.statements) == 6
    assert hash_calls == ["correct horse", "correct horse"]


@pytest.mark.asyncio
async def test_registration_rate_limit_uses_rolling_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(auth_module, "monotonic", lambda: now[0])
    db = FakeSession()
    app = registration_limiter_app(db, limit=1)

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.11", 12345)),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/auth/register",
            json=invalid_invite_payload(),
        )
        now[0] += 59.9
        limited = await client.post(
            "/auth/register",
            json=invalid_invite_payload(),
        )
        now[0] += 0.2
        after_window = await client.post(
            "/auth/register",
            json=invalid_invite_payload(),
        )

    assert first.status_code == 400
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "1"
    assert after_window.status_code == 400
    assert len(db.statements) == 2


@pytest.mark.asyncio
async def test_registration_rate_limit_can_be_disabled() -> None:
    db = FakeSession()
    app = registration_limiter_app(db, limit=0)

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.12", 12345)),
        base_url="http://test",
    ) as client:
        responses = [
            await client.post(
                "/auth/register",
                json=invalid_invite_payload(f"user-{index}"),
            )
            for index in range(12)
        ]

    assert {response.status_code for response in responses} == {400}
    assert len(db.statements) == 12


@pytest.mark.asyncio
async def test_login_rate_limit_rejects_before_repeated_database_work() -> None:
    db = FakeSession(results=[[]])

    async def get_db():
        yield db

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        login_rate_limit_per_minute=1,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.13", 12345)),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/auth/login",
            json={"username": "asuka", "password": "wrong password"},
        )
        limited = await client.post(
            "/auth/login",
            json={"username": "asuka", "password": "wrong password"},
        )

    assert first.status_code == 401
    assert limited.status_code == 429
    assert limited.json()["detail"] == "Too many login attempts"
    assert limited.headers["retry-after"] == "60"
    assert len(db.statements) == 1


@pytest.mark.asyncio
async def test_refresh_rate_limit_rejects_before_repeated_token_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decode_calls: list[str] = []
    monkeypatch.setattr(
        auth_module,
        "decode_token",
        lambda _security, token: decode_calls.append(token) or None,
    )

    async def get_db():
        yield FakeSession()

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        refresh_rate_limit_per_minute=1,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app, client=("203.0.113.14", 12345)),
        base_url="http://test",
    ) as client:
        first = await client.post(
            "/auth/refresh",
            json={"refresh_token": "not-a-token"},
        )
        limited = await client.post(
            "/auth/refresh",
            json={"refresh_token": "not-a-token"},
        )

    assert first.status_code == 401
    assert limited.status_code == 429
    assert limited.json()["detail"] == "Too many refresh attempts"
    assert decode_calls == ["not-a-token"]


@pytest.mark.asyncio
async def test_login_and_refresh_request_bodies_are_bounded() -> None:
    async def get_db():
        yield FakeSession()

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        username = await client.post(
            "/auth/login",
            json={"username": "u" * 65, "password": "correct horse"},
        )
        password = await client.post(
            "/auth/login",
            json={"username": "asuka", "password": "🔥" * 19},
        )
        refresh = await client.post(
            "/auth/refresh",
            json={"refresh_token": "t" * 4097},
        )

    assert username.status_code == 422
    assert password.status_code == 422
    assert refresh.status_code == 422
    schemas = app.openapi()["components"]["schemas"]
    assert schemas["_LoginIn"]["properties"]["username"]["maxLength"] == 64
    assert schemas["_LoginIn"]["properties"]["password"]["maxLength"] == 72
    assert schemas["_RefreshIn"]["properties"]["refresh_token"]["maxLength"] == 4096


def test_registration_rate_limit_bounds_and_prunes_client_buckets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(auth_module, "monotonic", lambda: now[0])
    limiter = auth_module._RegistrationRateLimiter(limit=1, max_clients=2)

    limiter.check(registration_request("203.0.113.1"))
    limiter.check(registration_request("203.0.113.2"))
    limiter.check(registration_request("203.0.113.3"))
    assert len(limiter._buckets) == 2

    now[0] += 61
    limiter.check(registration_request("203.0.113.4"))
    assert list(limiter._buckets) == ["203.0.113.4"]


def test_registration_rate_limit_is_thread_safe() -> None:
    limiter = auth_module._RegistrationRateLimiter(limit=10, max_clients=16)

    def attempt() -> bool:
        try:
            limiter.check(registration_request("203.0.113.20"))
        except HTTPException as exc:
            assert exc.status_code == 429
            return False
        return True

    with ThreadPoolExecutor(max_workers=20) as executor:
        outcomes = list(executor.map(lambda _: attempt(), range(20)))

    assert outcomes.count(True) == 10
    assert outcomes.count(False) == 10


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
                        request=registration_request(),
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
                    request=registration_request(),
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
