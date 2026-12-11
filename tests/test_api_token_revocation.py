"""Opt-in: a password change or "sign out everywhere" also ends API tokens.

Wired like the applications: ``create_auth_bundle`` with browser sessions and
a domain route, ``/notes``, that also accepts API tokens. The deployment and
its helpers are the password-change suite's.
"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from fastapi import FastAPI

from inator_backend_kit import (
    AuthConfig,
    BackendDependencies,
    SecurityConfig,
    create_auth_bundle,
    create_auth_router,
    create_backend_dependencies,
    hash_token,
)
from inator_backend_kit.auth import API_TOKEN_REVOCATION_UNAVAILABLE
from test_password_change import (
    NEW_PASSWORD,
    PASSWORD,
    SECRET,
    ApiToken,
    BrowserSession,
    Deployment,
    Invite,
    UpdateMe,
    User,
    add_user,
    browser,
    browser_session_config,
    change_password,
    deploy,
    error_code,
    me_status,
    sign_in,
    stored_hash,
)

OTHER_TOKEN = "test_someone_elses"


async def add_token(deployment: Deployment, user_id: UUID, plaintext: str) -> None:
    async with deployment.sessions() as db:
        db.add(
            ApiToken(
                user_id=user_id,
                name="cli",
                prefix="test_",
                last4=plaintext[-4:],
                token_hash=hash_token(plaintext),
            )
        )
        await db.commit()


async def tokens_of(deployment: Deployment, user_id: UUID) -> int:
    async with deployment.sessions() as db:
        rows = await db.execute(select(ApiToken.id).where(ApiToken.user_id == user_id))
        return len(rows.all())


async def script_status(deployment: Deployment, plaintext: str) -> int:
    async with browser(deployment.app) as script:
        response = await script.get("/notes", headers={"X-API-Token": plaintext})
    return response.status_code


async def accounts_with_tokens(deployment: Deployment) -> tuple[UUID, UUID]:
    """``casey`` with two API tokens and ``jordan`` with one."""
    user_id = await add_user(deployment)
    other_id = await add_user(deployment, "jordan")
    await add_token(deployment, user_id, "test_laptop_cli")
    await add_token(deployment, user_id, "test_backup_job")
    await add_token(deployment, other_id, OTHER_TOKEN)
    return user_id, other_id


async def revoke_all(deployment: Deployment) -> None:
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)
        response = await tab.post(
            "/auth/revoke-all",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 200, response.text
        assert await me_status(tab, token) == 401


async def password_change(deployment: Deployment, **fields) -> None:
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)
        assert (await change_password(tab, token, **fields)).status_code == 204


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [{}, {"token_revoked_on_password_change": False}],
    ids=["default", "off"],
)
async def test_api_tokens_survive_a_password_change_unless_asked(
    tmp_path: Path, options: dict
) -> None:
    deployment = await deploy(tmp_path, **options)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        await password_change(deployment)

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_password_change_can_end_every_api_token_of_the_account(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_revoked_on_password_change=True)
    try:
        user_id, other_id = await accounts_with_tokens(deployment)

        await password_change(deployment)

        assert await script_status(deployment, "test_laptop_cli") == 401
        assert await script_status(deployment, "test_backup_job") == 401
        assert await tokens_of(deployment, user_id) == 0
        # Another account's token is not this account's to end.
        assert await script_status(deployment, OTHER_TOKEN) == 200
        assert await tokens_of(deployment, other_id) == 1
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_refused_password_change_keeps_the_api_tokens(tmp_path: Path) -> None:
    deployment = await deploy(tmp_path, token_revoked_on_password_change=True)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        async with browser(deployment.app) as tab:
            token = await sign_in(tab)
            refused = await change_password(tab, token, current="not my password")
        assert refused.status_code == 400

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [{}, {"revoke_api_tokens": False}],
    ids=["field-absent", "field-false"],
)
async def test_api_tokens_survive_a_password_change_the_user_did_not_extend(
    tmp_path: Path, fields: dict
) -> None:
    deployment = await deploy(tmp_path)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        await password_change(deployment, **fields)

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_user_can_end_every_api_token_with_the_password_change(
    tmp_path: Path,
) -> None:
    """The per-request choice, on an app that leaves the option off."""
    deployment = await deploy(tmp_path)
    try:
        user_id, other_id = await accounts_with_tokens(deployment)

        await password_change(deployment, revoke_api_tokens=True)

        assert await script_status(deployment, "test_laptop_cli") == 401
        assert await script_status(deployment, "test_backup_job") == 401
        assert await tokens_of(deployment, user_id) == 0
        assert await script_status(deployment, OTHER_TOKEN) == 200
        assert await tokens_of(deployment, other_id) == 1
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_application_option_ends_the_tokens_even_when_the_user_says_no(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_revoked_on_password_change=True)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        await password_change(deployment, revoke_api_tokens=False)

        assert await script_status(deployment, "test_laptop_cli") == 401
        assert await tokens_of(deployment, user_id) == 0
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_refused_password_change_keeps_the_tokens_the_user_asked_to_end(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        async with browser(deployment.app) as tab:
            token = await sign_in(tab)
            refused = await change_password(
                tab, token, current="not my password", revoke_api_tokens=True
            )
        assert refused.status_code == 400

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_request_to_end_tokens_the_router_cannot_reach_changes_nothing(
    tmp_path: Path,
) -> None:
    """An ``AuthConfig`` without ``token_model`` cannot delete API tokens.

    The user asked for the tokens to end with the change; doing only half of
    it would leave them believing their tokens are gone.
    """
    deployment = await deploy(tmp_path)
    try:
        user_id, _ = await accounts_with_tokens(deployment)
        before = await stored_hash(deployment, user_id)
        dependencies = deployment.dependencies
        app = FastAPI()
        app.include_router(
            create_auth_router(
                AuthConfig(
                    user_model=User,
                    get_db=dependencies.get_db,
                    get_current_user=dependencies.get_jwt_user,
                    security=dependencies.security,
                    user_out_fn=lambda user: {"id": str(user.id)},
                    update_me_schema=UpdateMe,
                    apply_update_fn=lambda _user, _payload: None,
                    browser_session=browser_session_config(),
                )
            )
        )

        async with browser(app) as tab:
            token = await sign_in(tab)
            refused = await change_password(tab, token, revoke_api_tokens=True)

        assert refused.status_code == 422
        assert error_code(refused) == API_TOKEN_REVOCATION_UNAVAILABLE
        assert await stored_hash(deployment, user_id) == before
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["yes", 1, None])
async def test_only_a_json_boolean_asks_to_end_the_tokens(
    tmp_path: Path, value: object
) -> None:
    deployment = await deploy(tmp_path)
    try:
        user_id, _ = await accounts_with_tokens(deployment)
        before = await stored_hash(deployment, user_id)

        async with browser(deployment.app) as tab:
            token = await sign_in(tab)
            refused = await tab.post(
                "/auth/password",
                json={
                    "current_password": PASSWORD,
                    "new_password": NEW_PASSWORD,
                    "revoke_api_tokens": value,
                },
                headers={"Authorization": f"Bearer {token}"},
            )

        assert refused.status_code == 422
        assert await stored_hash(deployment, user_id) == before
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {},
        {"token_revoked_on_revoke_all": False},
        # The two options are separate: one does not switch on the other.
        {"token_revoked_on_password_change": True},
    ],
    ids=["default", "off", "password-change-only"],
)
async def test_api_tokens_survive_sign_out_everywhere_unless_asked(
    tmp_path: Path, options: dict
) -> None:
    deployment = await deploy(tmp_path, **options)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        await revoke_all(deployment)

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_sign_out_everywhere_can_end_every_api_token_of_the_account(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_revoked_on_revoke_all=True)
    try:
        user_id, other_id = await accounts_with_tokens(deployment)

        await revoke_all(deployment)

        assert await script_status(deployment, "test_laptop_cli") == 401
        assert await script_status(deployment, "test_backup_job") == 401
        assert await tokens_of(deployment, user_id) == 0
        assert await script_status(deployment, OTHER_TOKEN) == 200
        assert await tokens_of(deployment, other_id) == 1
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_revoke_all_only_does_not_touch_tokens_on_a_password_change(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, token_revoked_on_revoke_all=True)
    try:
        user_id, _ = await accounts_with_tokens(deployment)

        await password_change(deployment)

        assert await script_status(deployment, "test_laptop_cli") == 200
        assert await tokens_of(deployment, user_id) == 2
    finally:
        await deployment.engine.dispose()


REVOCATION_OPTIONS = ["token_revoked_on_password_change", "token_revoked_on_revoke_all"]


def wiring_dependencies(*, browser_sessions: bool) -> BackendDependencies:
    """Dependencies for wiring only: no engine, no request is ever served."""
    return create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=async_sessionmaker(),
        security=SecurityConfig(secret=SECRET),
        browser_session_model=BrowserSession if browser_sessions else None,
    )


@pytest.mark.parametrize("option", REVOCATION_OPTIONS)
def test_the_bundle_refuses_the_options_without_browser_sessions(option: str) -> None:
    with pytest.raises(ValueError, match=f"{option} needs browser_session"):
        create_auth_bundle(
            user_model=User,
            invite_model=Invite,
            token_model=ApiToken,
            dependencies=wiring_dependencies(browser_sessions=False),
            token_prefix="test_",
            **{option: True},
        )


@pytest.mark.parametrize("option", REVOCATION_OPTIONS)
def test_the_auth_router_refuses_the_options_without_a_token_model(
    option: str,
) -> None:
    dependencies = wiring_dependencies(browser_sessions=True)
    with pytest.raises(ValueError, match=f"{option} needs token_model"):
        create_auth_router(
            AuthConfig(
                user_model=User,
                get_db=dependencies.get_db,
                get_current_user=dependencies.get_jwt_user,
                security=dependencies.security,
                user_out_fn=lambda user: {},
                update_me_schema=UpdateMe,
                apply_update_fn=lambda user, payload: None,
                browser_session=browser_session_config(),
                **{option: True},
            )
        )
