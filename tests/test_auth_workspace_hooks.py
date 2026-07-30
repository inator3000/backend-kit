from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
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
    BrowserSessionConfig,
    IntegerBrowserSessionMixin,
    SecurityConfig,
    create_auth_router,
    decode_token,
    hash_password,
    make_get_current_user,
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


class BrowserSession(IntegerBrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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


def test_browser_session_config_requires_explicit_insecure_dev_override() -> None:
    with pytest.raises(ValueError, match="allow_insecure_dev"):
        BrowserSessionConfig(secure=False)
    with pytest.raises(ValueError, match="same_site"):
        BrowserSessionConfig(same_site="none")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cookie_path"):
        BrowserSessionConfig(cookie_path="api/auth")
    with pytest.raises(ValueError, match="exact http"):
        BrowserSessionConfig(allowed_origins=("https://app.test/path",))
    with pytest.raises(ValueError, match="must use HTTPS"):
        BrowserSessionConfig(public_origin="http://app.test")
    with pytest.raises(ValueError, match="family_cookie_name"):
        BrowserSessionConfig(family_cookie_name="inator_refresh_token")
    with pytest.raises(ValueError, match="family_cookie_grace"):
        BrowserSessionConfig(family_cookie_grace=timedelta(0))

    config = BrowserSessionConfig(
        cookie_path="/auth",
        secure=False,
        allow_insecure_dev=True,
        allowed_origins=("HTTP://LOCALHOST:5173",),
    )
    assert config.secure is False
    assert config.allowed_origins == ("http://localhost:5173",)
    assert config.family_cookie_name == "inator_refresh_token_family"
    assert config.family_cookie_grace == timedelta(minutes=5)
    assert BrowserSessionConfig().allow_legacy_body_refresh is False


def test_legacy_auth_contract_remains_json_token_pair_without_logout() -> None:
    cfg = AuthConfig(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        legacy_bearer_refresh=True,
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))
    openapi = app.openapi()

    assert "/auth/logout" not in openapi["paths"]
    login_schema = openapi["paths"]["/auth/login"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    refresh_schema = openapi["paths"]["/auth/refresh"]["post"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert login_schema["$ref"].endswith("/AuthTokensOut")
    assert refresh_schema["$ref"].endswith("/AuthTokensOut")
    assert "requestBody" in openapi["paths"]["/auth/refresh"]["post"]


def test_browser_session_router_requires_persisted_session_model_contract() -> None:
    base_config = dict(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )
    with pytest.raises(ValueError, match="session_model is required"):
        create_auth_router(
            AuthConfig(
                **base_config,
                browser_session=BrowserSessionConfig(),
            )
        )
    with pytest.raises(ValueError, match="missing required fields"):
        create_auth_router(
            AuthConfig(
                **base_config,
                browser_session=BrowserSessionConfig(session_model=object),
            )
        )


def test_auth_router_requires_exactly_one_explicit_refresh_mode() -> None:
    base_config = dict(
        user_model=User,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
    )

    with pytest.raises(ValueError, match="exactly one refresh mode"):
        create_auth_router(AuthConfig(**base_config))
    with pytest.raises(ValueError, match="exactly one refresh mode"):
        create_auth_router(
            AuthConfig(
                **base_config,
                legacy_bearer_refresh=True,
                browser_session=BrowserSessionConfig(session_model=BrowserSession),
            )
        )


async def _browser_test_app(
    tmp_path: Path,
    database_name: str,
) -> tuple[object, async_sessionmaker, SecurityConfig, FastAPI]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / database_name}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as db:
            yield db

    security = SecurityConfig(
        secret="test-secret-that-is-at-least-32-bytes-long",
    )
    get_current_user = make_get_current_user(User, get_db, security)
    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=get_current_user,
        security=security,
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            public_origin="https://spa.test",
            session_model=BrowserSession,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))
    return engine, sessions, security, app


@pytest.mark.asyncio
async def test_browser_session_register_refresh_rotation_and_logout(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'browser.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as db:
            yield db

    security = SecurityConfig(
        secret="test-secret-that-is-at-least-32-bytes-long",
    )
    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=security,
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            allowed_origins=("https://spa.test",),
            session_model=BrowserSession,
            allow_legacy_body_refresh=False,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": "https://spa.test"},
        ) as client:
            registered = await client.post(
                "/auth/register",
                json={
                    "username": "asuka",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            assert set(registered.json()) == {"access_token"}
            assert registered.headers["cache-control"] == "no-store"
            first_refresh = client.cookies.get("inator_refresh_token")
            assert first_refresh
            decoded = decode_token(security, first_refresh)
            assert decoded is not None
            assert decoded["type"] == "refresh"
            assert decoded["jti"]
            assert decoded["sid"]
            initial_expiry = decoded["exp"]
            async with sessions() as db:
                stored_session = (await db.execute(select(BrowserSession))).scalar_one()
            assert str(stored_session.id) == decoded["sid"]
            assert (
                stored_session.current_jti_hash
                == sha256(decoded["jti"].encode("utf-8")).hexdigest()
            )
            assert stored_session.current_jti_hash != decoded["jti"]
            assert int(stored_session.expires_at.timestamp()) == initial_expiry
            cookie_header = registered.headers["set-cookie"].lower()
            assert "httponly" in cookie_header
            assert "secure" in cookie_header
            assert "samesite=strict" in cookie_header
            assert "path=/auth" in cookie_header

            refreshed = await client.post("/auth/refresh")
            assert refreshed.status_code == 200
            assert set(refreshed.json()) == {"access_token"}
            second_refresh = client.cookies.get("inator_refresh_token")
            assert second_refresh and second_refresh != first_refresh
            second_claims = decode_token(security, second_refresh)
            assert second_claims is not None
            assert second_claims["sid"] == decoded["sid"]
            assert second_claims["jti"] != decoded["jti"]
            assert second_claims["exp"] == initial_expiry

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={
                    "Origin": "https://spa.test",
                    "Cookie": f"inator_refresh_token={first_refresh}",
                },
            ) as replay_client:
                replayed = await replay_client.post("/auth/refresh")
            assert replayed.status_code == 401
            assert replayed.headers["cache-control"] == "no-store"
            assert "max-age=0" in replayed.headers["set-cookie"].lower()

            # A stale pre-rotation cookie must still revoke the complete
            # family. This closes the "refresh committed, logout arrived
            # before Set-Cookie" resurrection race.
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={
                    "Origin": "https://spa.test",
                    "Cookie": f"inator_refresh_token={first_refresh}",
                },
            ) as stale_logout_client:
                stale_logout = await stale_logout_client.post("/auth/logout")
            assert stale_logout.status_code == 200
            revoked_current = await client.post("/auth/refresh")
            assert revoked_current.status_code == 401

            relogged = await client.post(
                "/auth/login",
                json={"username": "asuka", "password": "correct horse"},
            )
            assert relogged.status_code == 200
            second_family_refresh = client.cookies.get("inator_refresh_token")
            assert second_family_refresh
            refreshed_again = await client.post("/auth/refresh")
            assert refreshed_again.status_code == 200
            current_refresh = client.cookies.get("inator_refresh_token")
            assert current_refresh and current_refresh != second_family_refresh

            logged_out = await client.post("/auth/logout")
            assert logged_out.json() == {"ok": True}
            logout_cookie = logged_out.headers["set-cookie"].lower()
            assert "max-age=0" in logout_cookie
            assert "path=/auth" in logout_cookie
            assert client.cookies.get("inator_refresh_token") is None
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={
                    "Origin": "https://spa.test",
                    "Cookie": f"inator_refresh_token={current_refresh}",
                },
            ) as replay_client:
                replayed_after_logout = await replay_client.post("/auth/refresh")
            assert replayed_after_logout.status_code == 401

            logged_in = await client.post(
                "/auth/login",
                json={"username": "asuka", "password": "correct horse"},
            )
            assert logged_in.status_code == 200
            assert set(logged_in.json()) == {"access_token"}
            assert client.cookies.get("inator_refresh_token")
            await client.post("/auth/logout")

            rejected = await client.post("/auth/refresh")
            assert rejected.status_code == 401
            assert rejected.json()["detail"] == "Missing refresh token"
            final_mode_body = await client.post(
                "/auth/refresh",
                json={
                    "refresh_token": auth_module.make_refresh_token(
                        security,
                        decoded["sub"],
                    )
                },
            )
            assert final_mode_body.status_code == 401
            assert final_mode_body.json()["detail"] == "Missing refresh token"

        openapi = app.openapi()
        login_schema = openapi["paths"]["/auth/login"]["post"]["responses"]["200"][
            "content"
        ]["application/json"]["schema"]
        refresh_operation = openapi["paths"]["/auth/refresh"]["post"]
        assert login_schema["$ref"].endswith("/AuthAccessTokenOut")
        assert refresh_operation["responses"]["200"]["content"]["application/json"][
            "schema"
        ]["$ref"].endswith("/AuthAccessTokenOut")
        assert "requestBody" not in refresh_operation
        cookie_scheme = openapi["components"]["securitySchemes"]["BrowserRefreshCookie"]
        assert cookie_scheme == {
            "type": "apiKey",
            "in": "cookie",
            "name": "inator_refresh_token",
        }
        assert {"BrowserRefreshCookie": []} in refresh_operation["security"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_browser_logout_family_hint_revokes_a_deferred_refresh_successor(
    tmp_path: Path,
) -> None:
    engine, _sessions, _security, app = await _browser_test_app(
        tmp_path,
        "browser-family-hint.db",
    )
    origin_headers = {"Origin": "https://spa.test"}

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers=origin_headers,
        ) as setup_client:
            registered = await setup_client.post(
                "/auth/register",
                json={
                    "username": "family-hint",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            initial_refresh = setup_client.cookies.get("inator_refresh_token")
            family_hint = setup_client.cookies.get("inator_refresh_token_family")
            assert initial_refresh
            assert family_hint

        # The refresh transaction commits, but its successor Set-Cookie has not
        # reached the tab that initiates logout.
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={
                **origin_headers,
                "Cookie": f"inator_refresh_token={initial_refresh}",
            },
        ) as refresh_client:
            refreshed = await refresh_client.post("/auth/refresh")
            assert refreshed.status_code == 200
            successor = refresh_client.cookies.get("inator_refresh_token")
            assert successor and successor != initial_refresh

        # At the expiry boundary the browser can omit the refresh cookie. The
        # longer-lived, non-refreshable HttpOnly family hint still makes logout
        # a bounded sid+sub revocation.
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={
                **origin_headers,
                "Cookie": f"inator_refresh_token_family={family_hint}",
            },
        ) as logout_client:
            logged_out = await logout_client.post("/auth/logout")
            assert logged_out.status_code == 200
            cleared = "\n".join(logged_out.headers.get_list("set-cookie")).lower()
            assert "inator_refresh_token=" in cleared
            assert "inator_refresh_token_family=" in cleared
            assert cleared.count("max-age=0") == 2

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={
                **origin_headers,
                "Cookie": f"inator_refresh_token={successor}",
            },
        ) as replay_client:
            replayed = await replay_client.post("/auth/refresh")
            assert replayed.status_code == 401
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_browser_logout_accepts_an_expired_signed_stale_generation(
    tmp_path: Path,
) -> None:
    engine, _sessions, security, app = await _browser_test_app(
        tmp_path,
        "browser-expired-logout.db",
    )
    origin_headers = {"Origin": "https://spa.test"}

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers=origin_headers,
        ) as setup_client:
            registered = await setup_client.post(
                "/auth/register",
                json={
                    "username": "expired-family",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            initial_refresh = setup_client.cookies.get("inator_refresh_token")
            assert initial_refresh
            initial_claims = decode_token(security, initial_refresh)
            assert initial_claims is not None
            refreshed = await setup_client.post("/auth/refresh")
            assert refreshed.status_code == 200
            successor = setup_client.cookies.get("inator_refresh_token")
            assert successor and successor != initial_refresh

        expired_stale = auth_module.make_refresh_token(
            security,
            initial_claims["sub"],
            token_id=initial_claims["jti"],
            session_id=initial_claims["sid"],
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        assert decode_token(security, expired_stale) is None
        assert decode_token(security, expired_stale, verify_exp=False) is not None

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={
                **origin_headers,
                "Cookie": f"inator_refresh_token={expired_stale}",
            },
        ) as logout_client:
            logged_out = await logout_client.post("/auth/logout")
            assert logged_out.status_code == 200

        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={
                **origin_headers,
                "Cookie": f"inator_refresh_token={successor}",
            },
        ) as replay_client:
            replayed = await replay_client.post("/auth/refresh")
            assert replayed.status_code == 401
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_browser_session_rejects_missing_and_untrusted_origins() -> None:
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
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            session_model=BrowserSession,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://api.test",
    ) as client:
        missing = await client.post(
            "/auth/login",
            json={"username": "asuka", "password": "correct horse"},
        )
        foreign = await client.post(
            "/auth/logout",
            headers={"Origin": "https://attacker.test"},
        )
        foreign_refresh = await client.post(
            "/auth/refresh",
            headers={
                "Origin": "https://attacker.test",
                "Cookie": "inator_refresh_token=invalid",
            },
        )
        same_origin = await client.post(
            "/auth/logout",
            headers={"Origin": "https://api.test"},
        )

    assert missing.status_code == 403
    assert foreign.status_code == 403
    assert foreign_refresh.status_code == 403
    assert "set-cookie" not in foreign_refresh.headers
    assert same_origin.status_code == 200


@pytest.mark.asyncio
async def test_browser_session_public_https_origin_survives_internal_http_scheme() -> (
    None
):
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
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            public_origin="https://health.test",
            session_model=BrowserSession,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://backend-internal",
    ) as client:
        accepted = await client.post(
            "/auth/logout",
            headers={"Origin": "https://health.test"},
        )
        internal_origin = await client.post(
            "/auth/logout",
            headers={"Origin": "http://backend-internal"},
        )

    assert accepted.status_code == 200
    assert internal_origin.status_code == 403


@pytest.mark.asyncio
async def test_browser_session_transitionally_migrates_legacy_body_but_rejects_it_as_cookie(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as db:
            yield db

    security = SecurityConfig(
        secret="test-secret-that-is-at-least-32-bytes-long",
    )
    async with sessions() as db:
        user = User(
            username="legacy-user",
            password_hash=hash_password("correct horse"),
            email=None,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        legacy_refresh = auth_module.make_refresh_token(security, user.id)

    cfg = AuthConfig(
        user_model=User,
        get_db=get_db,
        get_current_user=unused_dependency,
        security=security,
        user_out_fn=lambda current: {"id": current.id},
        update_me_schema=UpdateMe,
        apply_update_fn=lambda current, payload: None,
        invite_model=None,
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            public_origin="https://spa.test",
            session_model=BrowserSession,
            allow_legacy_body_refresh=True,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": "https://spa.test"},
        ) as client:
            old_client_login = await client.post(
                "/auth/login",
                json={"username": "legacy-user", "password": "correct horse"},
            )
            assert old_client_login.status_code == 200
            assert set(old_client_login.json()) == {
                "access_token",
                "refresh_token",
            }
            client.cookies.clear()
            old_client_register = await client.post(
                "/auth/register",
                json={
                    "username": "legacy-register",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert old_client_register.status_code == 200
            assert set(old_client_register.json()) == {
                "access_token",
                "refresh_token",
            }
            client.cookies.clear()
            client.cookies.set(
                "inator_refresh_token",
                legacy_refresh,
                domain="api.test",
                path="/auth",
            )
            cookie_attempt = await client.post("/auth/refresh")
            assert cookie_attempt.status_code == 401

            client.cookies.clear()
            migrated = await client.post(
                "/auth/refresh",
                json={"refresh_token": legacy_refresh},
            )
            assert migrated.status_code == 200
            assert set(migrated.json()) == {"access_token", "refresh_token"}
            next_legacy_refresh = migrated.json()["refresh_token"]
            migrated_cookie = client.cookies.get("inator_refresh_token")
            assert migrated_cookie
            migrated_claims = decode_token(security, migrated_cookie)
            assert migrated_claims is not None
            assert migrated_claims["sid"]
            assert migrated_claims["jti"]

            cookie_refresh = await client.post("/auth/refresh")
            assert cookie_refresh.status_code == 200
            assert set(cookie_refresh.json()) == {
                "access_token",
                "refresh_token",
            }

            # A cached old client that does not send cookies can continue its
            # body-token contract throughout the transitional window.
            client.cookies.clear()
            old_client_refresh = await client.post(
                "/auth/refresh",
                json={"refresh_token": next_legacy_refresh},
            )
            assert old_client_refresh.status_code == 200
            assert set(old_client_refresh.json()) == {
                "access_token",
                "refresh_token",
            }

        operation = app.openapi()["paths"]["/auth/refresh"]["post"]
        assert "requestBody" in operation
        assert {"BrowserRefreshCookie": []} in operation["security"]
        transition_schema = operation["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        assert transition_schema["$ref"].endswith("/AuthTokensOut")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_refresh_reuse_revokes_the_winning_family(
    tmp_path: Path,
) -> None:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'concurrent-browser.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db():
        async with sessions() as db:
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
        browser_session=BrowserSessionConfig(
            cookie_path="/auth",
            public_origin="https://spa.test",
            session_model=BrowserSession,
            allow_legacy_body_refresh=False,
        ),
    )
    app = FastAPI()
    app.include_router(create_auth_router(cfg))

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": "https://spa.test"},
        ) as setup_client:
            registered = await setup_client.post(
                "/auth/register",
                json={
                    "username": "concurrent",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            initial_refresh = setup_client.cookies.get("inator_refresh_token")
            assert initial_refresh

        async with (
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as first_client,
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as second_client,
        ):
            for refresh_client in (first_client, second_client):
                refresh_client.cookies.set(
                    "inator_refresh_token",
                    initial_refresh,
                    domain="api.test",
                    path="/auth",
                )
            responses = await asyncio.gather(
                first_client.post("/auth/refresh"),
                second_client.post("/auth/refresh"),
            )
            assert sorted(response.status_code for response in responses) == [200, 401]
            winner = first_client if responses[0].status_code == 200 else second_client
            winner_refresh = await winner.post("/auth/refresh")
            assert winner_refresh.status_code == 401
            assert winner_refresh.headers["cache-control"] == "no-store"
            assert "max-age=0" in winner_refresh.headers["set-cookie"].lower()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delayed_replay_after_several_rotations_revokes_family(
    tmp_path: Path,
) -> None:
    engine, _sessions, _security, app = await _browser_test_app(
        tmp_path,
        "delayed-replay.db",
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": "https://spa.test"},
        ) as client:
            registered = await client.post(
                "/auth/register",
                json={
                    "username": "delayed-replay",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            first_refresh = client.cookies.get("inator_refresh_token")
            assert first_refresh
            for _ in range(3):
                assert (await client.post("/auth/refresh")).status_code == 200
            current_refresh = client.cookies.get("inator_refresh_token")
            assert current_refresh and current_refresh != first_refresh

            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={
                    "Origin": "https://spa.test",
                    "Cookie": f"inator_refresh_token={first_refresh}",
                },
            ) as replay_client:
                replayed = await replay_client.post("/auth/refresh")
            assert replayed.status_code == 401
            assert (await client.post("/auth/refresh")).status_code == 401
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_rejects_database_and_jwt_expiry_and_clears_cookie(
    tmp_path: Path,
) -> None:
    engine, sessions, security, app = await _browser_test_app(
        tmp_path,
        "browser-expiry.db",
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
            headers={"Origin": "https://spa.test"},
        ) as client:
            registered = await client.post(
                "/auth/register",
                json={
                    "username": "expiry",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            refresh_token = client.cookies.get("inator_refresh_token")
            assert refresh_token
            claims = decode_token(security, refresh_token)
            assert claims is not None

            async with sessions() as db:
                session = (await db.execute(select(BrowserSession))).scalar_one()
                session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                await db.commit()

            database_expired = await client.post("/auth/refresh")
            assert database_expired.status_code == 401
            assert database_expired.headers["cache-control"] == "no-store"
            assert "max-age=0" in database_expired.headers["set-cookie"].lower()

            expired_jwt = auth_module.make_refresh_token(
                security,
                claims["sub"],
                token_id=claims["jti"],
                session_id=claims["sid"],
                expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
            client.cookies.set(
                "inator_refresh_token",
                expired_jwt,
                domain="api.test",
                path="/auth",
            )
            jwt_expired = await client.post("/auth/refresh")
            assert jwt_expired.status_code == 401
            assert jwt_expired.headers["cache-control"] == "no-store"
            assert "max-age=0" in jwt_expired.headers["set-cookie"].lower()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_logout_revokes_only_the_presented_session_family(
    tmp_path: Path,
) -> None:
    engine, _sessions, _security, app = await _browser_test_app(
        tmp_path,
        "logout-isolation.db",
    )
    try:
        async with (
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as first_client,
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as second_client,
        ):
            registered = await first_client.post(
                "/auth/register",
                json={
                    "username": "two-sessions",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            logged_in = await second_client.post(
                "/auth/login",
                json={"username": "two-sessions", "password": "correct horse"},
            )
            assert logged_in.status_code == 200

            assert (await first_client.post("/auth/logout")).status_code == 200
            assert (await second_client.post("/auth/refresh")).status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_revoke_all_is_bearer_protected_and_user_isolated(
    tmp_path: Path,
) -> None:
    engine, _sessions, _security, app = await _browser_test_app(
        tmp_path,
        "revoke-all.db",
    )
    try:
        async with (
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as first_user,
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as first_user_second_session,
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as other_user,
        ):
            first_registered = await first_user.post(
                "/auth/register",
                json={
                    "username": "revoke-owner",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert first_registered.status_code == 200
            owner_access = first_registered.json()["access_token"]
            assert (
                await first_user_second_session.post(
                    "/auth/login",
                    json={
                        "username": "revoke-owner",
                        "password": "correct horse",
                    },
                )
            ).status_code == 200
            assert (
                await other_user.post(
                    "/auth/register",
                    json={
                        "username": "other-user",
                        "password": "correct horse",
                        "email": None,
                    },
                )
            ).status_code == 200

            missing_bearer = await first_user.post("/auth/revoke-all")
            assert missing_bearer.status_code == 401
            revoked = await first_user.post(
                "/auth/revoke-all",
                headers={"Authorization": f"Bearer {owner_access}"},
            )
            assert revoked.status_code == 200
            assert revoked.json() == {"ok": True}
            assert revoked.headers["cache-control"] == "no-store"
            assert "max-age=0" in revoked.headers["set-cookie"].lower()

            assert (await first_user.post("/auth/refresh")).status_code == 401
            assert (
                await first_user_second_session.post("/auth/refresh")
            ).status_code == 401
            assert (await other_user.post("/auth/refresh")).status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_cannot_resurrect_family_racing_revoke_all(
    tmp_path: Path,
) -> None:
    engine, sessions, _security, app = await _browser_test_app(
        tmp_path,
        "refresh-revoke-race.db",
    )
    try:
        async with (
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as refresh_client,
            AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://api.test",
                headers={"Origin": "https://spa.test"},
            ) as revoke_client,
        ):
            registered = await refresh_client.post(
                "/auth/register",
                json={
                    "username": "revoke-race",
                    "password": "correct horse",
                    "email": None,
                },
            )
            assert registered.status_code == 200
            access_token = registered.json()["access_token"]

            refresh_response, revoke_response = await asyncio.gather(
                refresh_client.post("/auth/refresh"),
                revoke_client.post(
                    "/auth/revoke-all",
                    headers={"Authorization": f"Bearer {access_token}"},
                ),
            )
            assert refresh_response.status_code in {200, 401}
            assert revoke_response.status_code == 200
            assert (await refresh_client.post("/auth/refresh")).status_code == 401

            async with sessions() as db:
                stored = (await db.execute(select(BrowserSession))).scalar_one()
            assert stored.revoked_at is not None
    finally:
        await engine.dispose()


def test_auth_config_keeps_pre_browser_session_positional_field_order() -> None:
    assert list(AuthConfig.__dataclass_fields__) == [
        "user_model",
        "get_db",
        "get_current_user",
        "security",
        "user_out_fn",
        "update_me_schema",
        "apply_update_fn",
        "invite_model",
        "extra_register_fields",
        "id_parser",
        "after_register_fn",
        "me_extra_fn",
        "me_response_model",
        "registration_rate_limit_per_minute",
        "registration_rate_limit_max_clients",
        "login_rate_limit_per_minute",
        "refresh_rate_limit_per_minute",
        "rate_limit_client_key",
        "legacy_bearer_refresh",
        "browser_session",
    ]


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
        legacy_bearer_refresh=True,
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
        legacy_bearer_refresh=True,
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
