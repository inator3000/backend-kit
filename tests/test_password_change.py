"""``POST /auth/password``: a signed-in browser changes its own password.

The application is wired the way the Inator applications wire theirs:
``create_backend_dependencies`` plus ``create_auth_bundle`` with browser
sessions, and a domain route that also accepts API tokens (``/notes``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import bcrypt
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import DateTime, String, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthConfig,
    BackendDependencies,
    BrowserSessionConfig,
    CreatedAtMixin,
    PasswordWorkLimiter,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    UpdatedAtMixin,
    create_auth_bundle,
    create_auth_router,
    create_backend_dependencies,
    hash_token,
    uuid7_foreign_key,
)
from inator_backend_kit.auth import (
    CURRENT_PASSWORD_INVALID,
    PASSWORD_CHANGE_RATE_LIMITED,
    PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION,
    PASSWORD_POLICY_VIOLATION,
)
from inator_backend_kit.security import hash_password, verify_password


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, UpdatedAtMixin, Base):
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
NEW_PASSWORD = "battery staple"
API_TOKEN = "test_secret"
# Verification accepts any bcrypt cost; a low one keeps the logins fast.
PASSWORD_HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()


class UpdateMe(BaseModel):
    email: str | None = None


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker
    dependencies: BackendDependencies


async def deploy(
    tmp_path: Path,
    *,
    legacy_body_refresh: bool = False,
    **bundle_options,
) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}",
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
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=browser_session_config(
            allow_legacy_body_refresh=legacy_body_refresh,
        ),
        **bundle_options,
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
        dependencies=dependencies,
    )


def browser_session_config(**options) -> BrowserSessionConfig:
    return BrowserSessionConfig(
        cookie_path="/auth",
        public_origin=ORIGIN,
        session_model=BrowserSession,
        **options,
    )


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path)
    try:
        yield deployed
    finally:
        await deployed.engine.dispose()


async def add_user(deployment: Deployment, username: str = "asuka") -> UUID:
    async with deployment.sessions() as db:
        user = User(username=username, password_hash=PASSWORD_HASH)
        db.add(user)
        await db.commit()
        return user.id


async def add_api_token(deployment: Deployment, user_id: UUID) -> None:
    async with deployment.sessions() as db:
        db.add(
            ApiToken(
                user_id=user_id,
                name="cli",
                prefix="test_",
                last4="cret",
                token_hash=hash_token(API_TOKEN),
            )
        )
        await db.commit()


async def stored_hash(deployment: Deployment, user_id: UUID) -> str:
    async with deployment.sessions() as db:
        return (
            await db.execute(select(User.password_hash).where(User.id == user_id))
        ).scalar_one()


def browser(app: FastAPI) -> AsyncClient:
    """One browser: its own cookie jar, and the SPA's Origin on every call."""
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def login(client: AsyncClient, password: str, username: str = "asuka"):
    return await client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )


async def sign_in(client: AsyncClient) -> str:
    response = await login(client, PASSWORD)
    assert response.status_code == 200
    return response.json()["access_token"]


async def change_password(
    client: AsyncClient,
    token: str | None,
    current: str = PASSWORD,
    new: str = NEW_PASSWORD,
):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return await client.post(
        "/auth/password",
        json={"current_password": current, "new_password": new},
        headers=headers,
    )


async def me_status(client: AsyncClient, token: str) -> int:
    response = await client.get(
        "/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    return response.status_code


def error_code(response) -> str:
    return response.json()["detail"]["code"]


@pytest.mark.asyncio
async def test_the_new_password_signs_in_and_the_old_one_no_longer_does(
    deployment: Deployment,
) -> None:
    await add_user(deployment)
    async with browser(deployment.app) as tab, browser(deployment.app) as other:
        token = await sign_in(tab)

        changed = await change_password(tab, token)

        assert changed.status_code == 204
        assert changed.headers["cache-control"] == "no-store"
        assert (await login(other, PASSWORD)).status_code == 401
        assert (await login(other, NEW_PASSWORD)).status_code == 200


@pytest.mark.asyncio
async def test_other_sessions_end_and_the_calling_session_keeps_working(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment)
    await add_user(deployment, "misaka")
    await add_api_token(deployment, user_id)
    async with (
        browser(deployment.app) as laptop,
        browser(deployment.app) as phone,
        browser(deployment.app) as someone_else,
        browser(deployment.app) as script,
    ):
        laptop_token = await sign_in(laptop)
        phone_token = await sign_in(phone)
        other_response = await login(someone_else, PASSWORD, username="misaka")
        other_token = other_response.json()["access_token"]

        assert (await change_password(laptop, laptop_token)).status_code == 204

        # The phone's access token and its refresh cookie are both dead.
        assert await me_status(phone, phone_token) == 401
        assert (await phone.post("/auth/refresh")).status_code == 401
        # The browser that changed the password stays signed in, refresh too.
        assert await me_status(laptop, laptop_token) == 200
        refreshed = await laptop.post("/auth/refresh")
        assert refreshed.status_code == 200
        assert await me_status(laptop, refreshed.json()["access_token"]) == 200
        # Another user's sessions and this user's API tokens are untouched.
        assert await me_status(someone_else, other_token) == 200
        notes = await script.get("/notes", headers={"X-API-Token": API_TOKEN})
        assert notes.status_code == 200


@pytest.mark.asyncio
async def test_an_api_token_cannot_change_the_password(deployment: Deployment) -> None:
    user_id = await add_user(deployment)
    await add_api_token(deployment, user_id)
    before = await stored_hash(deployment, user_id)

    async with browser(deployment.app) as script:
        refused = await script.post(
            "/auth/password",
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
            headers={"X-API-Token": API_TOKEN},
        )

    assert refused.status_code == 401
    assert await stored_hash(deployment, user_id) == before


@pytest.mark.asyncio
async def test_a_router_that_admits_api_tokens_still_refuses_them_here(
    tmp_path: Path,
) -> None:
    """An app may give the auth router its JWT-or-API-token dependency."""
    deployment = await deploy(tmp_path)
    try:
        user_id = await add_user(deployment)
        await add_api_token(deployment, user_id)
        before = await stored_hash(deployment, user_id)
        dependencies = deployment.dependencies
        app = FastAPI()
        app.include_router(
            create_auth_router(
                AuthConfig(
                    user_model=User,
                    get_db=dependencies.get_db,
                    get_current_user=dependencies.get_current_user,
                    security=dependencies.security,
                    user_out_fn=lambda user: {"id": str(user.id)},
                    update_me_schema=UpdateMe,
                    apply_update_fn=lambda _user, _payload: None,
                    browser_session=browser_session_config(),
                )
            )
        )

        async with browser(app) as script:
            refused = await script.post(
                "/auth/password",
                json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
                headers={"X-API-Token": API_TOKEN},
            )

        assert refused.status_code == 403
        assert error_code(refused) == PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION
        assert await stored_hash(deployment, user_id) == before
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_wrong_current_password_is_refused(deployment: Deployment) -> None:
    user_id = await add_user(deployment)
    before = await stored_hash(deployment, user_id)
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)

        refused = await change_password(tab, token, current="not the password")

        assert refused.status_code == 400
        assert error_code(refused) == CURRENT_PASSWORD_INVALID
        # A 400, not a 401: the session is fine and must not be refreshed.
        assert await me_status(tab, token) == 200
    assert await stored_hash(deployment, user_id) == before


@pytest.mark.asyncio
async def test_password_attempts_spend_the_login_limit(tmp_path: Path) -> None:
    deployment = await deploy(tmp_path, login_rate_limit_per_minute=4)
    try:
        user_id = await add_user(deployment)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)  # attempt 1 of 4
            for _ in range(3):
                wrong = await change_password(tab, token, current="guess")
                assert error_code(wrong) == CURRENT_PASSWORD_INVALID

            # The right password no longer gets through from this client...
            limited = await change_password(tab, token)
            assert limited.status_code == 429
            assert error_code(limited) == PASSWORD_CHANGE_RATE_LIMITED
            assert int(limited.headers["retry-after"]) >= 1
            # ...and neither does a sign-in: both draw on the same budget.
            assert (await login(tab, PASSWORD)).status_code == 429
        assert bcrypt.checkpw(
            PASSWORD.encode(),
            (await stored_hash(deployment, user_id)).encode(),
        )
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "new_password",
    ("five5", "é" * 37),
    ids=("shorter-than-registration-allows", "more-than-72-utf8-bytes"),
)
async def test_a_new_password_registration_would_refuse_is_refused(
    deployment: Deployment,
    new_password: str,
) -> None:
    user_id = await add_user(deployment)
    before = await stored_hash(deployment, user_id)
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)

        refused = await change_password(tab, token, new=new_password)

    assert refused.status_code == 422
    assert error_code(refused) == PASSWORD_POLICY_VIOLATION
    assert refused.json()["detail"]["params"] == {"min_length": 6, "max_bytes": 72}
    assert await stored_hash(deployment, user_id) == before


@pytest.mark.asyncio
async def test_the_shortest_password_registration_accepts_is_accepted(
    deployment: Deployment,
) -> None:
    await add_user(deployment)
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)

        assert (await change_password(tab, token, new="six6ix")).status_code == 204
        assert (await login(tab, "six6ix")).status_code == 200


@pytest.mark.asyncio
async def test_an_unauthenticated_request_is_refused(deployment: Deployment) -> None:
    user_id = await add_user(deployment)
    before = await stored_hash(deployment, user_id)
    async with browser(deployment.app) as tab:
        refused = await change_password(tab, None)

    assert refused.status_code == 401
    assert await stored_hash(deployment, user_id) == before


@pytest.mark.asyncio
async def test_a_request_from_an_untrusted_origin_is_refused(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment)
    before = await stored_hash(deployment, user_id)
    async with browser(deployment.app) as tab:
        token = await sign_in(tab)
        tab.headers["Origin"] = "https://evil.test"

        refused = await change_password(tab, token)

    assert refused.status_code == 403
    assert await stored_hash(deployment, user_id) == before


class InterruptedHashing(PasswordWorkLimiter):
    """Runs ``interruption`` just before the new password is hashed."""

    def __init__(self) -> None:
        super().__init__()
        self.interruption = None

    async def run(self, operation, /, *args):
        if operation is hash_password and self.interruption is not None:
            await self.interruption()
        return await super().run(operation, *args)


@pytest.mark.asyncio
async def test_a_session_revoked_while_hashing_changes_nothing(tmp_path: Path) -> None:
    """Revoke-all from another device wins over a change already under way."""
    limiter = InterruptedHashing()
    deployment = await deploy(tmp_path, password_work_limiter=limiter)
    try:
        user_id = await add_user(deployment)
        before = await stored_hash(deployment, user_id)

        async def revoke_every_session() -> None:
            async with deployment.sessions() as db:
                await db.execute(
                    update(BrowserSession)
                    .where(BrowserSession.user_id == user_id)
                    .values(revoked_at=datetime.now().astimezone())
                )
                await db.commit()

        limiter.interruption = revoke_every_session
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            refused = await change_password(tab, token)

        assert refused.status_code == 401
        assert await stored_hash(deployment, user_id) == before
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_a_password_replaced_while_hashing_is_not_overwritten(
    tmp_path: Path,
) -> None:
    limiter = InterruptedHashing()
    deployment = await deploy(tmp_path, password_work_limiter=limiter)
    try:
        user_id = await add_user(deployment)
        replaced = bcrypt.hashpw(b"set elsewhere", bcrypt.gensalt(rounds=4)).decode()

        async def replace_password() -> None:
            async with deployment.sessions() as db:
                await db.execute(
                    update(User)
                    .where(User.id == user_id)
                    .values(password_hash=replaced)
                )
                await db.commit()

        limiter.interruption = replace_password
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            refused = await change_password(tab, token)

        assert refused.status_code == 400
        assert error_code(refused) == CURRENT_PASSWORD_INVALID
        assert await stored_hash(deployment, user_id) == replaced
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_no_password_change_during_the_legacy_body_refresh_transition(
    tmp_path: Path,
) -> None:
    """A body refresh token from any earlier login would mint a new session."""
    deployment = await deploy(tmp_path, legacy_body_refresh=True)
    try:
        user_id = await add_user(deployment)
        before = await stored_hash(deployment, user_id)
        async with browser(deployment.app) as tab:
            token = await sign_in(tab)

            refused = await change_password(tab, token)

        assert refused.status_code == 404
        assert await stored_hash(deployment, user_id) == before
    finally:
        await deployment.engine.dispose()


class ChangeAfterVerifying(PasswordWorkLimiter):
    """Runs ``change`` once, right after the next password verification."""

    def __init__(self) -> None:
        super().__init__()
        self.change = None

    async def run(self, operation, /, *args):
        result = await super().run(operation, *args)
        if operation is verify_password and self.change is not None:
            change, self.change = self.change, None
            await change()
        return result


@pytest.mark.asyncio
async def test_a_sign_in_verified_before_a_change_commits_gets_no_session(
    tmp_path: Path,
) -> None:
    """Someone looping sign-ins with the leaked password cannot outlast it."""
    limiter = ChangeAfterVerifying()
    deployment = await deploy(tmp_path, password_work_limiter=limiter)
    try:
        await add_user(deployment)
        async with (
            browser(deployment.app) as owner,
            browser(deployment.app) as intruder,
        ):
            owner_token = await sign_in(owner)
            changes = []

            async def owner_changes_the_password() -> None:
                changes.append(await change_password(owner, owner_token))

            limiter.change = owner_changes_the_password
            late_sign_in = await login(intruder, PASSWORD)

            assert [change.status_code for change in changes] == [204]
            assert late_sign_in.status_code == 401
            assert (await intruder.post("/auth/refresh")).status_code == 401
            assert await me_status(owner, owner_token) == 200
    finally:
        await deployment.engine.dispose()


@pytest.mark.asyncio
async def test_signing_in_leaves_the_users_update_stamp_alone(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment)
    stamp = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    async with deployment.sessions() as db:
        await db.execute(update(User).where(User.id == user_id).values(updated_at=stamp))
        await db.commit()

    async with browser(deployment.app) as tab:
        await sign_in(tab)

    async with deployment.sessions() as db:
        updated_at = (
            await db.execute(select(User.updated_at).where(User.id == user_id))
        ).scalar_one()
    assert updated_at.replace(tzinfo=timezone.utc) == stamp
