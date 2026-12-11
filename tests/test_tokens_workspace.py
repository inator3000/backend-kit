from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import Integer, String, Uuid
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.requests import Request

import inator_backend_kit.tokens as token_module
from inator_backend_kit import (
    ApiTokenMixin,
    InvalidEntityId,
    SecurityConfig,
    TokensConfig,
    UUIDv7ApiTokenMixin,
    WorkspaceContext,
    create_tokens_router,
    get_request_auth_context,
    hash_token,
    make_access_token,
    make_api_token_auth,
    make_jwt_or_token_auth,
    uuid7,
)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String)


class Workspace(Base):
    __tablename__ = "workspaces"
    id: Mapped[object] = mapped_column(Uuid(as_uuid=True), primary_key=True)


class ApiToken(ApiTokenMixin, Base):
    __tablename__ = "api_tokens"


class UUIDApiToken(UUIDv7ApiTokenMixin, Base):
    __tablename__ = "uuid_api_tokens"


class FakeResult:
    def __init__(self, *, scalar=None, rows=None) -> None:
        self.scalar = scalar
        self.rows = rows or []

    def scalar_one_or_none(self):
        return self.scalar

    def scalars(self):
        return self

    def all(self):
        return self.rows


class FakeSession:
    def __init__(self, *results: FakeResult) -> None:
        self.results = list(results)
        self.statements = []
        self.added = []
        self.deleted = []
        self.commit_calls = 0

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)

    def add(self, value) -> None:
        self.added.append(value)

    async def delete(self, value) -> None:
        self.deleted.append(value)

    async def commit(self) -> None:
        self.commit_calls += 1

    async def refresh(self, value) -> None:
        if value.id is None:
            value.id = 1


async def unused_dependency():
    raise AssertionError("dependency should be passed explicitly")


def route_endpoint(router, suffix: str, method: str):
    return next(
        route.endpoint
        for route in router.routes
        if route.path.endswith(suffix) and method in route.methods
    )


def make_request(headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [
                (key.lower().encode("latin-1"), value.encode("latin-1"))
                for key, value in headers.items()
            ],
            "client": ("test", 1),
            "server": ("test", 443),
        }
    )


def token_row(user_id: int, workspace_id) -> ApiToken:
    return ApiToken(
        id=5,
        user_id=user_id,
        workspace_id=workspace_id,
        name="Fitness sync",
        prefix="health_",
        last4="abcd",
        token_hash=hash_token("health_secret"),
        created_at=datetime.now(timezone.utc),
        last_used_at=datetime.now(timezone.utc),
        expires_at=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token_model", "expected_schema"),
    [
        (ApiToken, {"type": "integer"}),
        (UUIDApiToken, {"type": "string", "format": "uuid"}),
    ],
)
async def test_revoke_token_openapi_matches_model_id_without_runtime_coercion(
    token_model: type,
    expected_schema: dict[str, str],
) -> None:
    parsed_values: list[object] = []
    db = FakeSession()

    def reject_token_id(value: object):
        parsed_values.append(value)
        raise InvalidEntityId("invalid test id")

    async def get_user():
        return User(id=11, username="jordan")

    async def get_workspace():
        return type("WorkspaceContext", (), {"id": uuid7()})()

    async def get_db():
        yield db

    app = FastAPI()
    app.include_router(
        create_tokens_router(
            TokensConfig(
                token_model=token_model,
                get_db=get_db,
                get_current_user=get_user,
                get_current_workspace=get_workspace,
                token_id_parser=reject_token_id,
            )
        )
    )

    parameters = app.openapi()["paths"]["/tokens/{token_id}"]["delete"]["parameters"]
    token_id_parameter = next(
        parameter for parameter in parameters if parameter["name"] == "token_id"
    )
    assert {
        key: token_id_parameter["schema"][key] for key in expected_schema
    } == expected_schema
    if "format" not in expected_schema:
        assert "format" not in token_id_parameter["schema"]

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://test",
    ) as client:
        response = await client.delete("/tokens/not-a-valid-id")

    assert response.status_code == 404
    assert response.json() == {"detail": "Token not found"}
    assert parsed_values == ["not-a-valid-id"]
    assert db.statements == []


@pytest.mark.asyncio
async def test_token_crud_uses_workspace_context_not_payload() -> None:
    user = User(id=11, username="jordan")
    workspace_id = uuid7()
    workspace = Workspace(id=workspace_id)
    context = WorkspaceContext(
        workspace=workspace,
        membership=type("Membership", (), {"role": "owner"})(),
        user=user,
    )

    async def get_workspace():
        return context

    router = create_tokens_router(
        TokensConfig(
            token_model=ApiToken,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
            get_current_workspace=get_workspace,
            prefix="health_",
        )
    )
    create_token = route_endpoint(router, "/tokens", "POST")
    list_tokens = route_endpoint(router, "/tokens", "GET")
    revoke_token = route_endpoint(router, "/tokens/{token_id}", "DELETE")

    create_db = FakeSession()
    created = await create_token(
        token_module._CreateTokenIn(name="Fitness sync", expiresIn="never"),
        user=user,
        workspace=context,
        db=create_db,
    )
    token = create_db.added[0]
    assert token.workspace_id == workspace_id
    assert token.user_id == user.id
    assert created["workspace_id"] == str(workspace_id)

    existing = token_row(user.id, workspace_id)
    list_db = FakeSession(FakeResult(rows=[existing]))
    listed = await list_tokens(user=user, workspace=context, db=list_db)
    assert listed[0]["workspace_id"] == str(workspace_id)
    list_sql = str(list_db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert "api_tokens.user_id = 11" in list_sql
    assert workspace_id.hex in list_sql

    revoke_db = FakeSession(FakeResult(scalar=existing))
    assert await revoke_token("5", user=user, workspace=context, db=revoke_db) == {
        "ok": True
    }
    revoke_sql = str(
        revoke_db.statements[0].compile(compile_kwargs={"literal_binds": True})
    )
    assert "api_tokens.user_id = 11" in revoke_sql
    assert workspace_id.hex in revoke_sql
    assert revoke_db.deleted == [existing]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expires_in",
    ["0d", "0y", "9999999999d", "9000y"],
    ids=["zero-days", "zero-years", "beyond-timedelta", "beyond-datetime"],
)
async def test_token_lifetime_that_is_zero_or_unrepresentable_is_refused(
    expires_in: str,
) -> None:
    user = User(id=11, username="jordan")
    context = WorkspaceContext(
        workspace=Workspace(id=uuid7()),
        membership=type("Membership", (), {"role": "owner"})(),
        user=user,
    )

    async def get_workspace():
        return context

    router = create_tokens_router(
        TokensConfig(
            token_model=ApiToken,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
            get_current_workspace=get_workspace,
            prefix="health_",
        )
    )
    create_token = route_endpoint(router, "/tokens", "POST")
    db = FakeSession()

    with pytest.raises(HTTPException) as refused:
        await create_token(
            token_module._CreateTokenIn(name="Fitness sync", expiresIn=expires_in),
            user=user,
            workspace=context,
            db=db,
        )

    assert refused.value.status_code == 400
    assert refused.value.detail == f"Invalid expires_in: {expires_in}"
    assert db.added == []


@pytest.mark.asyncio
async def test_api_token_auth_preserves_token_scope_on_request_state() -> None:
    user = User(id=3, username="casey")
    workspace_id = uuid7()
    token = token_row(user.id, workspace_id)
    db = FakeSession(FakeResult(scalar=token), FakeResult(scalar=user))
    dependency = make_api_token_auth(ApiToken, User, unused_dependency)
    request = make_request({"X-API-Token": "health_secret"})

    assert await dependency(request, db=db) is user
    auth = get_request_auth_context(request)
    assert auth is not None
    assert auth.kind == "api_token"
    assert auth.api_token is token
    assert auth.api_token.workspace_id == workspace_id


@pytest.mark.asyncio
async def test_combined_auth_marks_jwt_and_jwt_wins_over_api_token() -> None:
    user = User(id=9, username="jordan")
    security = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    dependency = make_jwt_or_token_auth(
        User,
        ApiToken,
        unused_dependency,
        security,
    )
    request = make_request({"X-API-Token": "ignored"})
    creds = HTTPAuthorizationCredentials(
        scheme="Bearer",
        credentials=make_access_token(security, user.id),
    )

    assert await dependency(
        request,
        creds=creds,
        db=FakeSession(FakeResult(scalar=user)),
    ) is user
    auth = get_request_auth_context(request)
    assert auth is not None
    assert auth.kind == "jwt"
    assert auth.api_token is None


@pytest.mark.asyncio
async def test_whoami_names_the_workspace_a_token_acts_in() -> None:
    user = User(id=3, username="casey")
    workspace_id = uuid7()
    token = token_row(user.id, workspace_id)
    db = FakeSession(FakeResult(scalar=token), FakeResult(scalar=user))
    dependency = make_api_token_auth(ApiToken, User, unused_dependency)
    router = create_tokens_router(
        TokensConfig(
            token_model=ApiToken,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
            get_current_workspace=unused_dependency,
            get_token_user=dependency,
            prefix="health_",
        )
    )
    whoami = route_endpoint(router, "/tokens/whoami", "GET")
    request = make_request({"X-API-Token": "health_secret"})

    answered = await whoami(request=request, user=await dependency(request, db=db))

    assert answered["workspace_id"] == str(workspace_id)
    assert answered["via"] == "api_token"
    assert answered["token_name"] == "Fitness sync"
