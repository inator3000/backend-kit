"""Redeeming invite codes at ``POST /auth/register``, wired like the apps.

The apps build their routers with ``create_auth_bundle`` and browser
sessions; every request comes from a peer address, which the per-client
limits key on.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import DateTime, String, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    BrowserSessionConfig,
    CreatedAtMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_backend_dependencies,
    uuid7_foreign_key,
)
from inator_backend_kit import auth as auth_module


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class Invite(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class ApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "api_tokens"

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


SECRET = "test-secret-that-is-at-least-32-bytes-long"
ORIGIN = "https://spa.test"
PASSWORD = "correct horse"
# Letters and digits that cannot be misread: no 0/O, no 1/I.
UNAMBIGUOUS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker


async def deploy(tmp_path: Path, **bundle_options) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'invites.db'}",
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
            browser_session=BrowserSessionConfig(
                cookie_path="/auth",
                public_origin=ORIGIN,
                session_model=BrowserSession,
            ),
            **bundle_options,
        )
    except BaseException:
        await engine.dispose()
        raise
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(bundle.invites_router)
    return Deployment(app=app, engine=engine, sessions=sessions)


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path)
    try:
        yield deployed
    finally:
        await deployed.engine.dispose()


def peer(app: FastAPI, address: str = "203.0.113.10") -> AsyncClient:
    """One client machine: its own address, cookie jar and the SPA's Origin."""
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 40000)),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def add_invite(deployment: Deployment, code: str) -> None:
    async with deployment.sessions() as db:
        db.add(Invite(code=code))
        await db.commit()


async def register(client: AsyncClient, code: str, username: str) -> Response:
    return await client.post(
        "/auth/register",
        json={"username": username, "password": PASSWORD, "invite_code": code},
    )


async def invite_used_by(deployment: Deployment, code: str) -> UUID | None:
    async with deployment.sessions() as db:
        return (
            await db.execute(select(Invite.used_by_user_id).where(Invite.code == code))
        ).scalar_one()


@pytest.mark.asyncio
async def test_a_code_in_the_old_short_format_still_redeems(
    deployment: Deployment,
) -> None:
    await add_invite(deployment, "WI-7HX9-AS")

    async with peer(deployment.app) as client:
        response = await register(client, "WI-7HX9-AS", "asuka")

    assert response.status_code == 200, response.text
    assert await invite_used_by(deployment, "WI-7HX9-AS") is not None


@pytest.mark.asyncio
async def test_a_new_code_carries_sixty_bits_and_redeems(
    deployment: Deployment,
) -> None:
    await add_invite(deployment, "WI-7HX9-AS")
    async with peer(deployment.app, "203.0.113.1") as inviter:
        signed_up = await register(inviter, "WI-7HX9-AS", "asuka")
        token = signed_up.json()["access_token"]
        created = await inviter.post(
            "/invites",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        )
    assert created.status_code == 200, created.text
    code = created.json()["code"]

    # Twelve characters of a 32-letter alphabet are 60 bits, grouped by four.
    letter = f"[{UNAMBIGUOUS}]"
    assert re.fullmatch(rf"WI-{letter}{{4}}-{letter}{{4}}-{letter}{{4}}", code), code

    async with peer(deployment.app, "203.0.113.2") as invitee:
        redeemed = await register(invitee, code, "misaka")
    assert redeemed.status_code == 200, redeemed.text
    assert await invite_used_by(deployment, code) is not None




@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        ("WI-7HX9-AS3K-M2QD", " wi-7hx9-as3k-m2qd\n"),
        ("WI-7HX9-AS3K-M2QD", "WI-7HX9-AS3K-M2QD "),
        ("WI-7HX9-AS", "wi-7Hx9-as"),
    ],
    ids=["lower-case-and-spaces", "trailing-space", "old-format-lower-case"],
)
async def test_a_kit_code_redeems_despite_case_and_surrounding_spaces(
    deployment: Deployment, clock: list[float], stored: str, typed: str
) -> None:
    """Pasting or retyping a code is not guessing: it neither fails nor
    spends the shared budget of wrong codes."""
    await add_invite(deployment, stored)

    async with peer(deployment.app) as client:
        response = await register(client, typed, "asuka")

    assert response.status_code == 200, response.text
    assert await invite_used_by(deployment, stored) is not None


@pytest.mark.asyncio
async def test_a_code_the_kit_did_not_generate_still_matches_case_exactly(
    deployment: Deployment, clock: list[float]
) -> None:
    # The bootstrap invite is secrets.token_urlsafe(16): mixed case matters.
    await add_invite(deployment, "Xq3-bootstrap_Code")

    async with peer(deployment.app, "203.0.113.1") as client:
        wrong_case = await register(client, "xq3-bootstrap_code", "asuka")
    async with peer(deployment.app, "203.0.113.2") as client:
        exact = await register(client, " Xq3-bootstrap_Code ", "misaka")

    assert wrong_case.status_code == 400
    assert exact.status_code == 200, exact.text

@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The auth router's monotonic clock, moved by hand."""
    now = [10_000.0]
    monkeypatch.setattr(auth_module, "monotonic", lambda: now[0])
    return now


async def guess_from_new_addresses(
    deployment: Deployment, count: int, *, first: int = 1
) -> list[Response]:
    """Wrong codes, each from an address the per-client limit has not seen."""
    responses = []
    for index in range(first, first + count):
        async with peer(deployment.app, f"198.51.100.{index}") as client:
            responses.append(
                await register(client, f"WI-GUES-S{index:03d}", f"guesser{index}")
            )
    return responses


@pytest.mark.asyncio
async def test_wrong_codes_from_many_addresses_spend_a_shared_budget(
    tmp_path: Path, clock: list[float]
) -> None:
    deployment = await deploy(
        tmp_path, invite_failure_limit=3, invite_failure_window_seconds=600
    )
    try:
        await add_invite(deployment, "WI-LIVE-CODE-AAAA")

        refused = await guess_from_new_addresses(deployment, 3)
        assert [response.status_code for response in refused] == [400, 400, 400]

        clock[0] += 100
        [limited] = await guess_from_new_addresses(deployment, 1, first=4)
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "500"

        # While the budget is spent nobody can test a code, so a live one is
        # refused too and stays unused: a 429 for wrong codes next to a 200
        # for the right one would let guessing go on.
        async with peer(deployment.app, "192.0.2.50") as invitee:
            held_off = await register(invitee, "WI-LIVE-CODE-AAAA", "misaka")
        assert held_off.status_code == 429
        assert await invite_used_by(deployment, "WI-LIVE-CODE-AAAA") is None

        clock[0] += 500
        async with peer(deployment.app, "192.0.2.50") as invitee:
            redeemed = await register(invitee, "WI-LIVE-CODE-AAAA", "misaka")
        assert redeemed.status_code == 200, redeemed.text
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_the_shared_budget_is_on_by_default(
    deployment: Deployment, clock: list[float]
) -> None:
    allowed = await guess_from_new_addresses(deployment, 25)
    assert {response.status_code for response in allowed} == {400}

    [limited] = await guess_from_new_addresses(deployment, 1, first=26)
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) <= 15 * 60


@pytest.mark.asyncio
async def test_redeemed_codes_do_not_spend_the_shared_budget(
    tmp_path: Path, clock: list[float]
) -> None:
    deployment = await deploy(tmp_path, invite_failure_limit=1)
    try:
        for index in range(3):
            await add_invite(deployment, f"WI-GOOD-CODE-000{index}")
            async with peer(deployment.app, f"192.0.2.{index + 1}") as client:
                response = await register(
                    client, f"WI-GOOD-CODE-000{index}", f"friend{index}"
                )
            assert response.status_code == 200, response.text

        guesses = await guess_from_new_addresses(deployment, 2)
        assert [response.status_code for response in guesses] == [400, 429]
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [None, 0])
async def test_the_shared_budget_can_be_switched_off(
    tmp_path: Path, clock: list[float], disabled: int | None
) -> None:
    deployment = await deploy(tmp_path, invite_failure_limit=disabled)
    try:
        guesses = await guess_from_new_addresses(deployment, 30)
        assert {response.status_code for response in guesses} == {400}
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options",
    [
        {"invite_failure_limit": -1},
        {"invite_failure_limit": True},
        {"invite_failure_window_seconds": 0},
    ],
)
async def test_wiring_refuses_a_budget_that_is_not_one(
    tmp_path: Path, options: dict
) -> None:
    with pytest.raises(ValueError, match="invite_failure"):
        await deploy(tmp_path, **options)


def test_retry_after_counts_failures_recorded_past_the_budget(
    clock: list[float],
) -> None:
    """Concurrent wrong codes can all pass the check before any of them is
    recorded, so the budget can hold more failures than its limit. Then it
    reopens only when enough of them have left the window, and Retry-After
    must say so rather than name the oldest one.

    The interleaving cannot be forced through HTTP, so this drives the
    router's budget directly.
    """
    budget = auth_module._InviteFailureBudget(limit=2, window_seconds=100)
    for _ in range(4):  # two over the limit: the overshoot
        budget.check()
        clock[0] += 10
    for _ in range(4):
        budget.record_failure()
        clock[0] += 10
    # Failures at 40, 50, 60 and 70 s; now is 80 s. Two must leave the
    # window before fewer than two remain: the one at 60 s, at 160 s.
    with pytest.raises(HTTPException) as refused:
        budget.check()
    assert refused.value.status_code == 429
    assert refused.value.headers["Retry-After"] == "80"

    clock[0] += 79
    with pytest.raises(HTTPException):
        budget.check()
    clock[0] += 1
    budget.check()
