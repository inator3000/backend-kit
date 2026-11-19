"""An API token that exists but must not sign anyone in.

Both dependencies that read ``X-API-Token`` (the token-only one and the
JWT-or-token one applications put on their routes) refuse a token past its
``expires_at`` and a token whose account is disabled, even while the row is
still there (an application's own disable, or a row an admin's disable has
not reached yet).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from _admin_deploy import (
    ApiToken,
    Deployment,
    User,
    client,
    deploy,
    first_admin,
    running,
    sqlite_url,
)
from inator_backend_kit import hash_token, make_api_token_auth

PLAINTEXT = "test_scripted_job_token"


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(sqlite_url(tmp_path))
    try:
        async with running(deployed):
            async with client(deployed.app) as http:
                await first_admin(http)
            yield deployed
    finally:
        await deployed.engine.dispose()


def dependencies(deployment: Deployment) -> dict[str, Callable[..., Any]]:
    async def get_db() -> AsyncIterator[Any]:
        async with deployment.sessions() as db:
            yield db

    return {
        "api-token": make_api_token_auth(ApiToken, User, get_db),
        "jwt-or-token": deployment.token_auth,
    }


async def answer(dependency: Callable[..., Any], token: str) -> int:
    async def whoami(user: Any = Depends(dependency)) -> dict:
        return {"username": user.username}

    probe = FastAPI()
    probe.add_api_route("/whoami", whoami)
    async with AsyncClient(
        transport=ASGITransport(app=probe), base_url="https://api.test"
    ) as http:
        return (await http.get("/whoami", headers={"X-API-Token": token})).status_code


async def store_token(deployment: Deployment, *, expires_at: datetime | None) -> None:
    async with deployment.sessions() as db:
        user = (await db.execute(User.__table__.select())).first()
        db.add(
            ApiToken(
                user_id=user.id,
                name="job",
                prefix="test_",
                last4=PLAINTEXT[-4:],
                token_hash=hash_token(PLAINTEXT),
                expires_at=expires_at,
            )
        )
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api-token", "jwt-or-token"])
async def test_an_expired_token_is_refused(deployment: Deployment, kind: str) -> None:
    dependency = dependencies(deployment)[kind]
    await store_token(deployment, expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))

    assert await answer(dependency, PLAINTEXT) == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api-token", "jwt-or-token"])
async def test_a_token_that_has_not_expired_signs_in(deployment: Deployment, kind: str) -> None:
    dependency = dependencies(deployment)[kind]
    await store_token(deployment, expires_at=datetime.now(timezone.utc) + timedelta(days=1))

    assert await answer(dependency, PLAINTEXT) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["api-token", "jwt-or-token"])
async def test_a_disabled_accounts_token_is_refused(deployment: Deployment, kind: str) -> None:
    dependency = dependencies(deployment)[kind]
    await store_token(deployment, expires_at=None)
    assert await answer(dependency, PLAINTEXT) == 200

    async with deployment.sessions() as db:
        await db.execute(update(User).values(disabled_at=datetime.now(timezone.utc)))
        await db.commit()

    assert await answer(dependency, PLAINTEXT) == 401
