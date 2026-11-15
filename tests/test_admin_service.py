"""The admin commands without HTTP, and the admin API's strict request bodies.

An application calls the same commands the routes do (a CLI, a job): each
owns its transaction, answers a finished response or raises a semantic
error, and a refusal leaves the database as it was.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import select

from inator_backend_kit import (
    AdminConfig,
    AdminService,
    ConflictError,
    NotFoundError,
)

from _admin_deploy import (
    ApiToken,
    BrowserSession,
    Deployment,
    Setting,
    User,
    bearer,
    client,
    deploy,
    first_admin,
    invited_user,
    login,
    running,
    sqlite_url,
)


def _unreachable() -> None:
    raise AssertionError("the service resolves no HTTP dependency")


CONFIG = AdminConfig(
    user_model=User,
    setting_model=Setting,
    get_db=_unreachable,
    get_current_user=_unreachable,
    session_model=BrowserSession,
    token_model=ApiToken,
)


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed):
            async with client(deployed.app) as http:
                admin = await first_admin(http)
                await invited_user(deployed, admin, "rei")
            yield deployed
    finally:
        await deployed.engine.dispose()


async def ids(deployment: Deployment) -> dict[str, str]:
    async with deployment.sessions() as db:
        users = (await db.execute(select(User))).scalars().all()
        return {user.username: str(user.id) for user in users}


async def admins(deployment: Deployment) -> set[str]:
    async with deployment.sessions() as db:
        rows = await db.execute(select(User.username).where(User.is_admin.is_(True)))
        return set(rows.scalars())


@pytest.mark.asyncio
async def test_a_command_answers_a_finished_response_and_persists(
    deployment: Deployment,
) -> None:
    users = await ids(deployment)
    async with deployment.sessions() as db:
        disabled = await AdminService.for_session(CONFIG, db).disable_user(
            users["rei"], actor_id=users["misaka"]
        )
    async with deployment.sessions() as db:
        stored = await db.get(User, UUID(users["rei"]))

    assert disabled.username == "rei"
    assert disabled.disabled is True
    assert stored is not None and stored.disabled_at is not None


@pytest.mark.asyncio
async def test_a_command_without_an_actor_answers_the_last_admins_row_as_the_last(
    deployment: Deployment,
) -> None:
    # A CLI is no account: the only enabled admin's row says it is the last,
    # after the command, whoever's it is; rei's (not an admin) does not.
    users = await ids(deployment)
    async with deployment.sessions() as db:
        service = AdminService.for_session(CONFIG, db)
        misaka = await service.enable_user(users["misaka"])
        rei = await service.enable_user(users["rei"])

    last = "The instance’s last admin: make another account an admin first"
    assert (misaka.can_change_admin, misaka.can_disable) == (False, False)
    assert (misaka.reasons.change_admin, misaka.reasons.disable) == (last, last)
    assert (rei.can_change_admin, rei.can_disable) == (True, True)


@pytest.mark.asyncio
async def test_a_refused_command_raises_a_semantic_error_and_changes_nothing(
    deployment: Deployment,
) -> None:
    users = await ids(deployment)
    async with deployment.sessions() as db:
        service = AdminService.for_session(CONFIG, db)
        with pytest.raises(ConflictError) as last:
            await service.update_user(users["misaka"], is_admin=False)
    async with deployment.sessions() as db:
        service = AdminService.for_session(CONFIG, db)
        with pytest.raises(NotFoundError) as missing:
            await service.enable_user("not-an-id")

    assert last.value.code == "last_admin"
    assert missing.value.code == "user_not_found"
    assert await admins(deployment) == {"misaka"}


@pytest.mark.asyncio
async def test_admin_request_bodies_refuse_unknown_fields(
    deployment: Deployment,
) -> None:
    users = await ids(deployment)
    async with client(deployment.app) as http:
        admin = bearer(await login(http, "misaka"))
        promote = await http.patch(
            f"/api/admin/users/{users['rei']}",
            json={"is_admin": True, "is_superuser": True},
            headers=admin,
        )
        settings = await http.patch(
            "/api/admin/settings",
            json={"registration_mode": "open", "registration_moed": "closed"},
            headers=admin,
        )
        mode = (await http.get("/api/admin/settings", headers=admin)).json()

    assert promote.status_code == 422
    assert settings.status_code == 422
    assert await admins(deployment) == {"misaka"}
    assert mode["registration_mode"] == "invite"
