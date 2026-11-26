"""The account's own browser sessions: listed, and signed out one by one or all but this one.

Wired the way the Inator applications wire auth (``create_backend_dependencies``
plus ``create_auth_bundle``). Each ``browser`` is one browser: its own cookie
jar, User-Agent and client address.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import bcrypt
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, String, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from pydantic import BaseModel

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionClientMixin,
    BrowserSessionConfig,
    SecurityConfig,
    CreatedAtMixin,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_auth_router,
    create_backend_dependencies,
    hash_token,
    parse_user_agent,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, BrowserSessionClientMixin, Base):
    __tablename__ = "browser_sessions"


class PlainBrowserSession(UUIDv7BrowserSessionMixin, Base):
    """An application that has not added the client columns (yet)."""

    __tablename__ = "plain_browser_sessions"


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
PASSWORD_HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()

FIREFOX_LINUX = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"
SAFARI_IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1"
)
CHROME_WINDOWS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker
    session_model: type
    dependencies: Any


async def deploy(tmp_path: Path, session_model: type) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}", connect_args={"timeout": 20}
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    security = SecurityConfig(secret=SECRET)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=security,
        browser_session_model=session_model,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=BrowserSessionConfig(
            cookie_path="/auth", public_origin=ORIGIN, session_model=session_model
        ),
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)

    @app.get("/notes")
    async def notes(user: User = Depends(dependencies.get_current_user)) -> dict:
        return {"owner": str(user.id)}

    return Deployment(
        app=app,
        engine=engine,
        sessions=sessions,
        session_model=session_model,
        dependencies=dependencies,
    )


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path, BrowserSession)
    try:
        yield deployed
    finally:
        await deployed.engine.dispose()


@pytest_asyncio.fixture
async def plain_deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path, PlainBrowserSession)
    try:
        yield deployed
    finally:
        await deployed.engine.dispose()


async def add_user(deployment: Deployment, username: str) -> UUID:
    async with deployment.sessions() as db:
        user = User(username=username, password_hash=PASSWORD_HASH)
        db.add(user)
        await db.commit()
        return user.id


def browser(
    deployment: Deployment, *, ip: str = "203.0.113.7", user_agent: str = FIREFOX_LINUX
) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=deployment.app, client=(ip, 51000)),
        base_url="https://api.test",
        headers={"Origin": ORIGIN, "User-Agent": user_agent},
    )


async def sign_in(client: AsyncClient, username: str) -> str:
    response = await client.post(
        "/auth/login", json={"username": username, "password": PASSWORD}
    )
    assert response.status_code == 200
    return response.json()["access_token"]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def listed(client: AsyncClient, token: str) -> list[dict]:
    response = await client.get("/auth/sessions", headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()


async def works(client: AsyncClient, token: str) -> bool:
    status = (await client.get("/notes", headers=bearer(token))).status_code
    assert status in {200, 401}
    return status == 200


@pytest.mark.asyncio
async def test_the_list_says_each_device_its_address_and_which_one_is_this(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    async with (
        browser(deployment, ip="203.0.113.7", user_agent=FIREFOX_LINUX) as laptop,
        browser(deployment, ip="198.51.100.4", user_agent=SAFARI_IPHONE) as phone,
    ):
        laptop_token = await sign_in(laptop, "asuka")
        await sign_in(phone, "asuka")

        sessions = await listed(laptop, laptop_token)

    assert len(sessions) == 2
    this, other = sessions
    assert this["current"] is True and other["current"] is False
    assert (this["browser"], this["os"], this["device"]) == (
        "Firefox",
        "Linux",
        "desktop",
    )
    assert this["ip_address"] == "203.0.113.7"
    assert this["user_agent"] == FIREFOX_LINUX
    assert (other["browser"], other["os"], other["device"]) == (
        "Safari",
        "iOS",
        "mobile",
    )
    assert other["ip_address"] == "198.51.100.4"
    for session in sessions:
        created = datetime.fromisoformat(session["created_at"])
        last_active = datetime.fromisoformat(session["last_active_at"])
        assert created.tzinfo is not None and last_active >= created
        assert datetime.fromisoformat(session["expires_at"]) > last_active


@pytest.mark.asyncio
async def test_nobody_sees_or_signs_out_another_accounts_sessions(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    await add_user(deployment, "misaka")
    async with browser(deployment) as asuka, browser(deployment) as misaka:
        asuka_token = await sign_in(asuka, "asuka")
        misaka_token = await sign_in(misaka, "misaka")
        (asuka_session,) = await listed(asuka, asuka_token)

        (misaka_session,) = await listed(misaka, misaka_token)
        assert misaka_session["id"] != asuka_session["id"]

        refused = await misaka.delete(
            f"/auth/sessions/{asuka_session['id']}", headers=bearer(misaka_token)
        )
        assert refused.status_code == 404
        others = await misaka.post(
            "/auth/sessions/revoke-others", headers=bearer(misaka_token)
        )
        assert others.status_code == 200 and others.json()["revoked"] == 0

        assert await works(asuka, asuka_token)
        assert len(await listed(asuka, asuka_token)) == 1


@pytest.mark.asyncio
async def test_signing_out_another_session_ends_it_at_once(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    async with (
        browser(deployment) as laptop,
        browser(deployment, user_agent=SAFARI_IPHONE) as phone,
    ):
        laptop_token = await sign_in(laptop, "asuka")
        phone_token = await sign_in(phone, "asuka")
        phone_session = next(
            one for one in await listed(laptop, laptop_token) if not one["current"]
        )

        revoked = await laptop.delete(
            f"/auth/sessions/{phone_session['id']}", headers=bearer(laptop_token)
        )

        assert revoked.status_code == 200
        # Its access token dies on its next request, its refresh cookie too.
        assert not await works(phone, phone_token)
        assert (await phone.post("/auth/refresh")).status_code == 401
        assert await works(laptop, laptop_token)
        assert [one["current"] for one in await listed(laptop, laptop_token)] == [True]
        again = await laptop.delete(
            f"/auth/sessions/{phone_session['id']}", headers=bearer(laptop_token)
        )
        assert again.status_code == 404


@pytest.mark.asyncio
async def test_signing_out_this_session_signs_this_browser_out(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    async with browser(deployment) as laptop:
        token = await sign_in(laptop, "asuka")
        (this,) = await listed(laptop, token)

        response = await laptop.delete(
            f"/auth/sessions/{this['id']}", headers=bearer(token)
        )

        assert response.status_code == 200
        cleared = response.headers.get_list("set-cookie")
        for cookie_name in ("inator_refresh_token", "inator_refresh_token_family"):
            assert any(
                cookie.startswith(f"{cookie_name}=") and "Max-Age=0" in cookie
                for cookie in cleared
            ), (cookie_name, cleared)
        assert not await works(laptop, token)
        assert (await laptop.post("/auth/refresh")).status_code == 401


@pytest.mark.asyncio
async def test_signing_out_every_other_session_keeps_this_one_and_other_accounts(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    await add_user(deployment, "misaka")
    async with (
        browser(deployment) as laptop,
        browser(deployment) as phone,
        browser(deployment) as tablet,
        browser(deployment) as someone_else,
    ):
        laptop_token = await sign_in(laptop, "asuka")
        phone_token = await sign_in(phone, "asuka")
        tablet_token = await sign_in(tablet, "asuka")
        other_token = await sign_in(someone_else, "misaka")

        response = await laptop.post(
            "/auth/sessions/revoke-others", headers=bearer(laptop_token)
        )

        assert response.status_code == 200 and response.json()["revoked"] == 2
        assert await works(laptop, laptop_token)
        assert not await works(phone, phone_token)
        assert not await works(tablet, tablet_token)
        assert await works(someone_else, other_token)
        assert (await phone.post("/auth/refresh")).status_code == 401
        assert [one["current"] for one in await listed(laptop, laptop_token)] == [True]


@pytest.mark.asyncio
async def test_ended_sessions_are_not_listed(deployment: Deployment) -> None:
    await add_user(deployment, "asuka")
    async with (
        browser(deployment) as laptop,
        browser(deployment) as signed_out,
        browser(deployment) as expired,
    ):
        token = await sign_in(laptop, "asuka")
        await sign_in(signed_out, "asuka")
        await sign_in(expired, "asuka")
        assert (await signed_out.post("/auth/logout")).status_code == 200
        expired_id = next(
            one["id"] for one in await listed(laptop, token) if not one["current"]
        )
        async with deployment.sessions() as db:
            await db.execute(
                update(BrowserSession)
                .where(BrowserSession.id == UUID(expired_id))
                .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
            )
            await db.commit()

        assert [one["current"] for one in await listed(laptop, token)] == [True]


@pytest.mark.asyncio
async def test_a_refresh_moves_last_active_and_records_the_new_address(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    async with browser(deployment, ip="203.0.113.7") as laptop:
        await sign_in(laptop, "asuka")
        cookies = laptop.cookies
        long_ago = datetime.now(timezone.utc) - timedelta(days=3)
        async with deployment.sessions() as db:
            await db.execute(update(BrowserSession).values(updated_at=long_ago))
            await db.commit()
    async with browser(
        deployment, ip="192.0.2.50", user_agent=CHROME_WINDOWS
    ) as same_cookie_elsewhere:
        same_cookie_elsewhere.cookies = cookies
        refreshed = await same_cookie_elsewhere.post("/auth/refresh")
        assert refreshed.status_code == 200
        token = refreshed.json()["access_token"]

        (session,) = await listed(same_cookie_elsewhere, token)

    assert datetime.fromisoformat(session["last_active_at"]) > long_ago + timedelta(
        days=2
    )
    assert session["ip_address"] == "192.0.2.50"
    assert (session["browser"], session["os"]) == ("Chrome", "Windows")


@pytest.mark.asyncio
async def test_sign_out_needs_the_applications_own_origin(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "asuka")
    async with browser(deployment) as laptop, browser(deployment) as phone:
        token = await sign_in(laptop, "asuka")
        phone_token = await sign_in(phone, "asuka")
        other = next(one for one in await listed(laptop, token) if not one["current"])
        foreign = {**bearer(token), "Origin": "https://evil.test"}

        assert (
            await laptop.delete(f"/auth/sessions/{other['id']}", headers=foreign)
        ).status_code == 403
        assert (
            await laptop.post("/auth/sessions/revoke-others", headers=foreign)
        ).status_code == 403
        assert await works(phone, phone_token)


class UpdateMe(BaseModel):
    pass


@pytest.mark.asyncio
async def test_an_api_token_cannot_list_or_end_browser_sessions(
    deployment: Deployment,
) -> None:
    """Even where the application gives the auth router its JWT-or-API-token dependency."""
    user_id = await add_user(deployment, "asuka")
    async with deployment.sessions() as db:
        db.add(
            ApiToken(
                user_id=user_id,
                name="cli",
                prefix="test_",
                last4="cret",
                token_hash=hash_token("test_secret"),
            )
        )
        await db.commit()
    dependencies = deployment.dependencies
    admits_tokens = FastAPI()
    admits_tokens.include_router(
        create_auth_router(
            AuthConfig(
                user_model=User,
                get_db=dependencies.get_db,
                get_current_user=dependencies.get_current_user,
                security=dependencies.security,
                user_out_fn=lambda user: {"id": str(user.id)},
                update_me_schema=UpdateMe,
                apply_update_fn=lambda _user, _payload: None,
                browser_session=BrowserSessionConfig(
                    cookie_path="/auth",
                    public_origin=ORIGIN,
                    session_model=BrowserSession,
                ),
            )
        )
    )
    async with (
        browser(deployment) as laptop,
        AsyncClient(
            transport=ASGITransport(app=admits_tokens),
            base_url="https://api.test",
            headers={"Origin": ORIGIN, "X-API-Token": "test_secret"},
        ) as script,
    ):
        token = await sign_in(laptop, "asuka")
        (session,) = await listed(laptop, token)

        for refused in (
            await script.get("/auth/sessions"),
            await script.post("/auth/sessions/revoke-others"),
            await script.delete(f"/auth/sessions/{session['id']}"),
        ):
            assert refused.status_code == 403, refused.text
            assert (
                refused.json()["detail"]["code"] == "sessions_require_browser_session"
            )
        assert await works(laptop, token)


@pytest.mark.asyncio
async def test_without_the_client_columns_the_list_has_times_and_no_device(
    plain_deployment: Deployment,
) -> None:
    await add_user(plain_deployment, "asuka")
    async with browser(plain_deployment) as laptop, browser(plain_deployment) as phone:
        token = await sign_in(laptop, "asuka")
        phone_token = await sign_in(phone, "asuka")
        assert (await laptop.post("/auth/refresh")).status_code == 200

        sessions = await listed(laptop, token)
        assert [one["current"] for one in sessions] == [True, False]
        for session in sessions:
            assert session["browser"] is session["os"] is session["device"] is None
            assert session["ip_address"] is session["user_agent"] is None
            assert session["last_active_at"]

        revoked = await laptop.delete(
            f"/auth/sessions/{sessions[1]['id']}", headers=bearer(token)
        )
        assert revoked.status_code == 200
        assert not await works(phone, phone_token)


@pytest.mark.parametrize(
    ("user_agent", "expected"),
    [
        (FIREFOX_LINUX, ("Firefox", "Linux", "desktop")),
        (SAFARI_IPHONE, ("Safari", "iOS", "mobile")),
        (CHROME_WINDOWS, ("Chrome", "Windows", "desktop")),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.2903.70",
            ("Edge", "Windows", "desktop"),
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/18.1 Safari/605.1.15",
            ("Safari", "macOS", "desktop"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.6778.81 Mobile Safari/537.36",
            ("Chrome", "Android", "mobile"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36",
            ("Chrome", "Android", "tablet"),
        ),
        (
            "Mozilla/5.0 (iPad; CPU OS 17_6 like Mac OS X) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) CriOS/131.0.6778.73 Mobile/15E148 Safari/604.1",
            ("Chrome", "iPadOS", "tablet"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 14; SAMSUNG SM-S921B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36",
            ("Samsung Internet", "Android", "mobile"),
        ),
        (
            "Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36 OPR/115.0.0.0",
            ("Opera", "ChromeOS", "desktop"),
        ),
        ("curl/8.5.0", (None, None, None)),
        ("", (None, None, None)),
        (None, (None, None, None)),
    ],
)
def test_a_user_agent_is_read_as_browser_system_and_device(
    user_agent: str | None, expected: tuple[str | None, str | None, str | None]
) -> None:
    parsed = parse_user_agent(user_agent)

    assert (parsed.browser, parsed.os, parsed.device) == expected
