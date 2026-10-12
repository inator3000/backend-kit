"""``POST /tokens`` with ``token_requires_password``: minting needs the password.

An access token lives ten minutes, an API token up to forever. Without this
option anyone holding a stolen access token (or a browser left signed in)
turns those minutes into a long-lived credential. With it, minting asks for
the current password, answers a wrong one exactly as ``POST /auth/password``
does, and spends the same login budget.

The application is wired as in ``test_password_change``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import bcrypt
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit import (
    PasswordWorkLimiter,
    SecurityConfig,
    TokensConfig,
    create_auth_bundle,
    create_backend_dependencies,
    create_tokens_router,
)
from inator_backend_kit.security import verify_password
from inator_backend_kit.auth import CURRENT_PASSWORD_INVALID
from inator_backend_kit.tokens import TOKEN_CREATE_RATE_LIMITED
from test_password_change import (
    PASSWORD,
    SECRET,
    ApiToken,
    Base,
    BrowserSession,
    ChangeAfterVerifying,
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
async def test_minting_with_the_current_password_returns_a_token(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_requires_password=True)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            minted = await mint(tab, token, current_password=PASSWORD)
            # The UI kit's panel sends its payload as is, in camelCase.
            panel = await mint(tab, token, currentPassword=PASSWORD)

            assert minted.status_code == 200
            assert minted.json()["plaintext"].startswith("test_")
            assert panel.status_code == 200
            assert [row["name"] for row in await listed(tab, token)] == ["cli", "cli"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_stolen_session_without_the_password_mints_nothing(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_requires_password=True)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            missing = await mint(tab, token)
            wrong = await mint(tab, token, current_password="not the password")

            assert missing.status_code == 422
            # The same refusal as POST /auth/password: a 400 with the stable
            # code, so the session is not mistaken for an expired one.
            assert wrong.status_code == 400
            assert error_code(wrong) == CURRENT_PASSWORD_INVALID
            assert (
                wrong.json()["detail"]["message"]
                == (
                    (await change_password(tab, token, current="nope")).json()[
                        "detail"
                    ]["message"]
                )
            )
            assert await listed(tab, token) == []
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_minting_attempts_spend_the_login_budget(tmp_path: Path) -> None:
    deployment = await deploy(
        tmp_path, token_requires_password=True, login_rate_limit_per_minute=4
    )
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)  # attempt 1 of 4
            for _ in range(3):
                wrong = await mint(tab, token, current_password="guess")
                assert error_code(wrong) == CURRENT_PASSWORD_INVALID

            # The right password no longer gets through from this client...
            limited = await mint(tab, token, current_password=PASSWORD)
            assert limited.status_code == 429
            assert error_code(limited) == TOKEN_CREATE_RATE_LIMITED
            assert int(limited.headers["retry-after"]) >= 1
            # ...and neither does a sign-in: both draw on the same budget.
            assert (await login(tab, PASSWORD)).status_code == 429
            assert await listed(tab, token) == []
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_by_default_minting_needs_the_password(tmp_path: Path) -> None:
    # K1-P2-3: on since 0.25.0, so a stolen access token alone mints nothing
    # in an app that never heard of the option.
    deployment = await deploy(tmp_path)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            assert (await mint(tab, token)).status_code == 422
        assert "currentPassword" in token_request_schema(deployment)["required"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_opting_out_minting_needs_no_password(tmp_path: Path) -> None:
    # token_requires_password=False keeps the pre-0.25 behaviour and contract.
    deployment = await deploy(tmp_path, token_requires_password=False)
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            minted = await mint(tab, token)

            assert minted.status_code == 200
        assert "currentPassword" not in token_request_schema(deployment)["properties"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_contract_asks_for_the_current_password(tmp_path: Path) -> None:
    # Generated clients must send it: it is a required field of the body.
    deployment = await deploy(tmp_path, token_requires_password=True)
    try:
        assert "currentPassword" in token_request_schema(deployment)["required"]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_password_changed_while_checking_mints_nothing(tmp_path: Path) -> None:
    # The old password was right when bcrypt ran, but the account's owner
    # changed it meanwhile (for instance after noticing the stolen session).
    limiter = ChangeAfterVerifying()
    deployment = await deploy(
        tmp_path, token_requires_password=True, password_work_limiter=limiter
    )
    try:
        user_id = await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            async def change_elsewhere() -> None:
                replaced = bcrypt.hashpw(b"changed", bcrypt.gensalt(rounds=4))
                async with deployment.sessions() as db:
                    await db.execute(
                        update(User)
                        .where(User.id == user_id)
                        .values(password_hash=replaced.decode())
                    )
                    await db.commit()

            limiter.change = change_elsewhere
            refused = await mint(tab, token, current_password=PASSWORD)

            assert refused.status_code == 400
            assert error_code(refused) == CURRENT_PASSWORD_INVALID
            assert await listed(tab, token) == []
    finally:
        await deployment.engine.dispose()


def test_a_router_that_requires_the_password_needs_an_attempt_budget() -> None:
    # Without one, POST /tokens would be an unthrottled password oracle for
    # whoever holds the stolen session: refuse to build it.
    async def dependency() -> None:
        return None

    with pytest.raises(ValueError, match="password_attempt_limiter"):
        create_tokens_router(
            TokensConfig(
                token_model=ApiToken,
                get_db=dependency,
                get_current_user=dependency,
                require_current_password=True,
            )
        )


@pytest.mark.parametrize("disabled", (None, 0))
def test_the_bundle_refuses_the_option_without_a_login_limit(
    tmp_path: Path, disabled: int | None
) -> None:
    with pytest.raises(ValueError, match="login_rate_limit_per_minute"):
        asyncio.run(
            deploy(
                tmp_path,
                token_requires_password=True,
                login_rate_limit_per_minute=disabled,
            )
        )


@pytest.mark.asyncio
async def test_an_account_deleted_while_checking_gets_a_401(tmp_path: Path) -> None:
    limiter = ChangeAfterVerifying()
    deployment = await deploy(
        tmp_path, token_requires_password=True, password_work_limiter=limiter
    )
    try:
        user_id = await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            async def delete_account() -> None:
                async with deployment.sessions() as db:
                    await db.execute(delete(User).where(User.id == user_id))
                    await db.commit()

            limiter.change = delete_account
            refused = await mint(tab, token, current_password=PASSWORD)

            assert refused.status_code == 401
    finally:
        await deployment.engine.dispose()


class ConnectionsDuringBcrypt(PasswordWorkLimiter):
    """Records how many pooled connections are checked out while bcrypt runs."""

    def __init__(self) -> None:
        super().__init__()
        self.engine = None
        self.checked_out: list[int] = []

    async def run(self, operation, /, *args):
        if operation is verify_password and self.engine is not None:
            self.checked_out.append(self.engine.pool.checkedout())
        return await super().run(operation, *args)


@pytest.mark.asyncio
async def test_bcrypt_runs_without_holding_a_database_connection(
    tmp_path: Path,
) -> None:
    # A burst of mint attempts must not hold the pool while CPU-bound bcrypt
    # runs, the same rule login and the password change follow.
    limiter = ConnectionsDuringBcrypt()
    deployment = await deploy(
        tmp_path, token_requires_password=True, password_work_limiter=limiter
    )
    try:
        await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)
            limiter.engine = deployment.engine
            limiter.checked_out.clear()

            await mint(tab, token, current_password=PASSWORD)
            await change_password(tab, token, current="not the password")

        assert limiter.checked_out == [0, 0]
    finally:
        await deployment.engine.dispose()
