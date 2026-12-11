"""API-token scopes: a token minted narrower than ``all`` reaches only routes
that accept one of its scopes, and a token from before scopes reaches all.

The application offers ``measurements`` besides ``all``. ``/documents``
accepts only ``all``; ``/measurements`` also accepts ``measurements``.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    API_TOKEN_SCOPE_INSUFFICIENT,
    ApiTokenScopesMixin,
    CreatedAtMixin,
    SecurityConfig,
    TokensConfig,
    UUIDv7AuthUserMixin,
    UUIDv7PrimaryKeyMixin,
    create_backend_dependencies,
    create_tokens_router,
    hash_token,
    make_access_token,
    require_api_token_scope,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class _TokenFields(UUIDv7PrimaryKeyMixin, CreatedAtMixin):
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


class ApiToken(ApiTokenScopesMixin, _TokenFields, Base):
    __tablename__ = "api_tokens"


class UnscopedApiToken(_TokenFields, Base):
    __tablename__ = "unscoped_api_tokens"


SECURITY = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes")
LEGACY_TOKEN = "test_minted-before-scopes"


@pytest_asyncio.fixture
async def api(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        user = User(username="casey", password_hash="unused")
        db.add(user)
        await db.flush()
        # A row as an application's migration leaves it: scopes NULL.
        db.add(
            ApiToken(
                user_id=user.id,
                name="fitness",
                prefix="test_",
                last4=LEGACY_TOKEN[-4:],
                token_hash=hash_token(LEGACY_TOKEN),
            )
        )
        await db.commit()
        user_id = user.id

    deps = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SECURITY,
    )

    async def documents_reader(
        request: Request, user=Depends(deps.get_current_user)
    ) -> None:
        require_api_token_scope(request)

    async def measurements_reader(
        request: Request, user=Depends(deps.get_current_user)
    ) -> None:
        require_api_token_scope(request, "measurements")

    app = FastAPI()
    app.include_router(
        create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                prefix="test_",
                scopes=("measurements",),
            )
        )
    )

    # The same tokens table after the application renamed its scope.
    app.include_router(
        create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=deps.get_db,
                get_current_user=deps.get_jwt_user,
                prefix="test_",
                scopes=("sync",),
            ),
            prefix="/renamed/tokens",
        )
    )

    async def guard_before_auth(request: Request) -> None:
        require_api_token_scope(request)

    @app.get(
        "/misordered",
        dependencies=[Depends(guard_before_auth), Depends(deps.get_current_user)],
    )
    async def misordered() -> dict:
        return {"ok": True}

    @app.get("/documents", dependencies=[Depends(documents_reader)])
    async def documents() -> dict:
        return {"ok": True}

    @app.get("/measurements", dependencies=[Depends(measurements_reader)])
    async def measurements() -> dict:
        return {"ok": True}

    jwt = {"Authorization": f"Bearer {make_access_token(SECURITY, user_id)}"}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://api.test"
    ) as client:
        yield client, jwt
    await engine.dispose()


async def mint(client: AsyncClient, jwt: dict, **body) -> dict:
    response = await client.post("/tokens", json={"name": "t", **body}, headers=jwt)
    assert response.status_code == 200, response.text
    return response.json()


async def reach(client: AsyncClient, plaintext: str) -> tuple[int, int]:
    headers = {"X-API-Token": plaintext}
    documents = await client.get("/documents", headers=headers)
    measurements = await client.get("/measurements", headers=headers)
    return documents.status_code, measurements.status_code


@pytest.mark.asyncio
async def test_measurements_token_reaches_only_measurement_routes(api) -> None:
    client, jwt = api
    token = await mint(client, jwt, scopes=["measurements"])
    assert token["scopes"] == ["measurements"]

    assert await reach(client, token["plaintext"]) == (403, 200)
    refused = await client.get(
        "/documents", headers={"X-API-Token": token["plaintext"]}
    )
    assert refused.json()["detail"]["code"] == API_TOKEN_SCOPE_INSUFFICIENT


@pytest.mark.asyncio
async def test_token_without_scopes_reaches_everything(api) -> None:
    client, jwt = api
    assert await reach(client, LEGACY_TOKEN) == (200, 200)

    default = await mint(client, jwt)
    assert default["scopes"] == ["all"]
    assert await reach(client, default["plaintext"]) == (200, 200)

    listed = (await client.get("/tokens", headers=jwt)).json()
    assert sorted(t["scopes"] for t in listed) == [["all"], ["all"]]


@pytest.mark.asyncio
async def test_all_wins_over_narrower_scopes(api) -> None:
    client, jwt = api
    token = await mint(client, jwt, scopes=["measurements", "all"])
    assert token["scopes"] == ["all"]
    assert await reach(client, token["plaintext"]) == (200, 200)


@pytest.mark.asyncio
async def test_browser_session_is_not_narrowed(api) -> None:
    client, jwt = api
    for path in ("/documents", "/measurements"):
        assert (await client.get(path, headers=jwt)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes", [["documents"], [], ["measurements "]])
async def test_unknown_or_empty_scopes_are_refused(api, scopes) -> None:
    client, jwt = api
    response = await client.post(
        "/tokens", json={"name": "t", "scopes": scopes}, headers=jwt
    )
    assert response.status_code == 422
    assert len((await client.get("/tokens", headers=jwt)).json()) == 1


@pytest.mark.asyncio
async def test_openapi_lists_the_offered_scopes(api) -> None:
    client, _ = api
    schema = (await client.get("/openapi.json")).json()
    body = schema["paths"]["/tokens"]["post"]["requestBody"]["content"]
    ref = body["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]
    scopes = schema["components"]["schemas"][ref]["properties"]["scopes"]
    assert scopes["items"]["enum"] == ["all", "measurements"]


@pytest.mark.asyncio
async def test_a_token_under_a_dropped_scope_name_still_lists(api) -> None:
    # The application renamed or dropped a scope after tokens were minted.
    client, jwt = api
    token = await mint(client, jwt, scopes=["measurements"])
    listed = (await client.get("/renamed/tokens", headers=jwt)).json()
    assert {t["id"]: t["scopes"] for t in listed}[token["id"]] == ["measurements"]


def test_scopes_need_a_column_and_exclude_all() -> None:
    async def unused() -> None:
        raise AssertionError

    with pytest.raises(ValueError, match="scopes column"):
        create_tokens_router(
            TokensConfig(
                token_model=UnscopedApiToken,
                get_db=unused,
                get_current_user=unused,
                scopes=("measurements",),
            )
        )
    with pytest.raises(ValueError, match="always offered"):
        create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=unused,
                get_current_user=unused,
                scopes=("all", "measurements"),
            )
        )


@pytest.mark.asyncio
async def test_a_guard_that_runs_before_authentication_fails_closed(api) -> None:
    client, jwt = api
    token = await mint(client, jwt, scopes=["measurements"])
    with pytest.raises(RuntimeError, match="before authentication"):
        await client.get("/misordered", headers={"X-API-Token": token["plaintext"]})


def test_offered_scopes_must_fit_the_column() -> None:
    async def unused() -> None:
        raise AssertionError

    with pytest.raises(ValueError, match="must fit"):
        create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=unused,
                get_current_user=unused,
                scopes=tuple(f"scope{i:03d}" for i in range(40)),
            )
        )
