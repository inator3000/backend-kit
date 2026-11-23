"""``POST /tokens`` does not ask for the current password.

Misaka dropped the gate: an account that signs in through OIDC has no
password to give. An application still wired with the old option and an older
UI kit still sending ``currentPassword`` keep working; the password change
keeps asking for the current password.

The application is wired as in ``test_password_change``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit import (
    SecurityConfig,
    TokensConfig,
    create_auth_bundle,
    create_backend_dependencies,
    create_tokens_router,
)
from inator_backend_kit.auth import CURRENT_PASSWORD_INVALID
from test_password_change import (
    PASSWORD,
    SECRET,
    ApiToken,
    Base,
    BrowserSession,
    Deployment,
    Invite,
    User,
    add_user,
    browser,
    browser_session_config,
    change_password,
    error_code,
    login,
    sign_in,
)


async def deploy(tmp_path: Path, **bundle_options) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession,
    )
    try:
        bundle = create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=dependencies,
            token_prefix="test_",
            browser_session=browser_session_config(),
            **bundle_options,
        )
    except BaseException:
        # A refused configuration must not leak the engine's connection.
        await engine.dispose()
        raise
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(bundle.tokens_router)
    return Deployment(
        app=app, engine=engine, sessions=sessions, dependencies=dependencies
    )


async def mint(client: AsyncClient, token: str, **body):
    return await client.post(
        "/tokens",
        json={"name": "cli", **body},
        headers={"Authorization": f"Bearer {token}"},
    )


async def listed(client: AsyncClient, token: str) -> list[dict]:
    response = await client.get("/tokens", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    return response.json()


def token_request_schema(deployment: Deployment) -> dict:
    document = deployment.app.openapi()
    operation = document["paths"]["/tokens"]["post"]
    ref = operation["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    return document["components"]["schemas"][ref.rsplit("/", 1)[1]]


@pytest.mark.asyncio
async def test_a_signed_in_user_mints_a_token_without_a_password(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            minted = await mint(tab, token)

            assert minted.status_code == 200
            assert minted.json()["plaintext"].startswith("test_")
            assert [row["name"] for row in await listed(tab, token)] == ["cli"]
        # Generated clients are not told to send one either.
        assert "currentPassword" not in token_request_schema(deployment)["properties"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_an_app_still_asking_for_the_password_mints_without_it(
    tmp_path: Path,
) -> None:
    # Every app passed token_requires_password=True; it is accepted and
    # ignored until 3.0, and no longer needs a login limit.
    deployment = await deploy(
        tmp_path, token_requires_password=True, login_rate_limit_per_minute=None
    )
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            assert (await mint(tab, token)).status_code == 200
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_hand_wired_router_with_the_old_option_mints_without_a_password(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path)
    try:
        router = create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=deployment.dependencies.get_db,
                get_current_user=deployment.dependencies.get_jwt_user,
                prefix="hand_",
                require_current_password=True,
            )
        )
        app = FastAPI()
        app.include_router(router)
        app.include_router(
            create_auth_bundle(
                user_model=User,
                invite_model=Invite,
                token_model=ApiToken,
                dependencies=deployment.dependencies,
                token_prefix="test_",
                browser_session=browser_session_config(),
            ).auth_router
        )
        await add_user(deployment)
        async with browser(app) as tab:
            token = await sign_in(tab)

            minted = await mint(tab, token)

            assert minted.status_code == 200
            assert minted.json()["plaintext"].startswith("hand_")
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_an_older_client_s_password_is_ignored_and_spends_no_login_budget(
    tmp_path: Path,
) -> None:
    # @inator/ui-kit <= 1.67 with requireCurrentPassword still sends it.
    deployment = await deploy(
        tmp_path, token_requires_password=True, login_rate_limit_per_minute=2
    )
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)  # attempt 1 of 2

            minted = [
                await mint(tab, token, currentPassword=password)
                for password in (PASSWORD, "not the password", "guess")
            ]

            assert [response.status_code for response in minted] == [200, 200, 200]
            assert len(await listed(tab, token)) == 3
            # Minting checked no password, so the sign-in budget is intact.
            assert (await login(tab, PASSWORD)).status_code == 200
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_password_change_still_needs_the_current_password(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            refused = await change_password(tab, token, current="not the password")

            assert refused.status_code == 400
            assert error_code(refused) == CURRENT_PASSWORD_INVALID
    finally:
        await deployment.engine.dispose()
