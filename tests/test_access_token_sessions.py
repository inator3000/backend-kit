"""Access tokens live and die with the browser session they were issued for.

The application here is wired the way the Inator applications wire theirs:
``create_backend_dependencies`` plus ``create_auth_bundle``, a JWT-only route
(``/auth/me``) and a domain route that also accepts API tokens (``/notes``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID

import bcrypt
import jwt
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import DateTime, String, event, select, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AuthConfig,
    BrowserSessionConfig,
    CreatedAtMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_auth_router,
    create_backend_dependencies,
    hash_token,
    make_access_token,
    make_get_current_user,
    make_refresh_token,
    uuid7,
    uuid7_foreign_key,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class OtherBrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "other_browser_sessions"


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
REFRESH_COOKIE = "inator_refresh_token"
PASSWORD = "correct horse"
# Verification accepts any bcrypt cost; a low one keeps the logins fast.
PASSWORD_HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()


@dataclass(frozen=True)
class Deployment:
    app: FastAPI
    engine: AsyncEngine
    sessions: async_sessionmaker
    security: SecurityConfig


async def deploy(tmp_path: Path, *, browser_sessions: bool) -> Deployment:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}",
        connect_args={"timeout": 20},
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
        browser_session_model=BrowserSession if browser_sessions else None,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=(
            BrowserSessionConfig(
                cookie_path="/auth",
                public_origin=ORIGIN,
                session_model=BrowserSession,
            )
            if browser_sessions
            else None
        ),
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)

    @app.get("/notes")
    async def notes(user: User = Depends(dependencies.get_current_user)) -> dict:
        return {"owner": str(user.id)}

    return Deployment(app=app, engine=engine, sessions=sessions, security=security)


@pytest_asyncio.fixture
async def deployment(tmp_path: Path) -> AsyncIterator[Deployment]:
    deployed = await deploy(tmp_path, browser_sessions=True)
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


def browser(deployment: Deployment) -> AsyncClient:
    """One browser: its own cookie jar, and the SPA's Origin on every call."""
    return AsyncClient(
        transport=ASGITransport(app=deployment.app),
        base_url="https://api.test",
        headers={"Origin": ORIGIN},
    )


async def sign_in(client: AsyncClient, username: str) -> str:
    response = await client.post(
        "/auth/login",
        json={"username": username, "password": PASSWORD},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


async def statuses(client: AsyncClient, token: str) -> tuple[int, int]:
    """Status from the JWT-only route and from the JWT-or-API-token route."""
    headers = {"Authorization": f"Bearer {token}"}
    me = await client.get("/auth/me", headers=headers)
    notes = await client.get("/notes", headers=headers)
    return me.status_code, notes.status_code


async def session_of(deployment: Deployment, user_id: UUID) -> UUID:
    async with deployment.sessions() as db:
        return (
            await db.execute(
                select(BrowserSession.id).where(BrowserSession.user_id == user_id)
            )
        ).scalar_one()


@pytest.mark.asyncio
async def test_access_token_works_while_its_browser_session_is_live(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        token = await sign_in(tab, "casey")

        assert await statuses(api, token) == (200, 200)


@pytest.mark.asyncio
async def test_logout_ends_the_access_tokens_of_that_session_only(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    async with (
        browser(deployment) as laptop,
        browser(deployment) as phone,
        browser(deployment) as api,
    ):
        laptop_token = await sign_in(laptop, "casey")
        phone_token = await sign_in(phone, "casey")

        assert (await laptop.post("/auth/logout")).status_code == 200

        assert await statuses(api, laptop_token) == (401, 401)
        assert await statuses(api, phone_token) == (200, 200)


@pytest.mark.asyncio
async def test_revoke_all_ends_every_access_token_of_that_user_only(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    await add_user(deployment, "jordan")
    async with (
        browser(deployment) as laptop,
        browser(deployment) as phone,
        browser(deployment) as someone_else,
        browser(deployment) as api,
    ):
        laptop_token = await sign_in(laptop, "casey")
        phone_token = await sign_in(phone, "casey")
        other_token = await sign_in(someone_else, "jordan")

        revoked = await laptop.post(
            "/auth/revoke-all",
            headers={"Authorization": f"Bearer {laptop_token}"},
        )
        assert revoked.status_code == 200

        assert await statuses(api, laptop_token) == (401, 401)
        assert await statuses(api, phone_token) == (401, 401)
        assert await statuses(api, other_token) == (200, 200)


@pytest.mark.asyncio
async def test_a_body_refresh_token_cannot_undo_a_sign_out_everywhere(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment, "casey")
    async with (
        browser(deployment) as laptop,
        browser(deployment) as phone,
        browser(deployment) as thief,
    ):
        laptop_token = await sign_in(laptop, "casey")
        await sign_in(phone, "casey")
        # Signed before the revoke and sent in the body, the way clients of
        # the token-pair contract refresh: no cookie, no session claims.
        pre_revoke = make_refresh_token(deployment.security, user_id)

        revoked = await laptop.post(
            "/auth/revoke-all",
            headers={"Authorization": f"Bearer {laptop_token}"},
        )
        assert revoked.status_code == 200

        refused = await thief.post(
            "/auth/refresh",
            json={"refresh_token": pre_revoke},
        )
        assert refused.status_code == 401
        assert refused.json()["detail"] == "Missing refresh token"
        assert "access_token" not in refused.json()
        assert not thief.cookies.get("inator_refresh_token")
        assert (await phone.post("/auth/refresh")).status_code == 401

    async with deployment.sessions() as db:
        live = (
            await db.execute(
                select(BrowserSession.id).where(
                    BrowserSession.user_id == user_id,
                    BrowserSession.revoked_at.is_(None),
                )
            )
        ).all()
    assert live == []


def refresh_token_without_a_token_id(
    deployment: Deployment, user_id: UUID, session_id: UUID | None
) -> str:
    """A validly signed refresh token that no cookie rotation ever issued."""
    if session_id is None:
        return make_refresh_token(deployment.security, user_id)
    # make_refresh_token refuses a session claim without a token ID, so the
    # claims are signed here directly.
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "sub": str(user_id),
            "type": "refresh",
            "sid": str(session_id),
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(days=1)).timestamp()),
        },
        deployment.security.secret,
        algorithm=deployment.security.algorithm,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "names_a_live_session",
    [False, True],
    ids=["no-session-claims", "live-session-no-token-id"],
)
async def test_a_refresh_cookie_without_a_token_id_is_refused(
    deployment: Deployment,
    names_a_live_session: bool,
) -> None:
    user_id = await add_user(deployment, "casey")
    async with browser(deployment) as laptop, browser(deployment) as thief:
        await sign_in(laptop, "casey")
        live_session = await session_of(deployment, user_id)
        forged = refresh_token_without_a_token_id(
            deployment,
            user_id,
            live_session if names_a_live_session else None,
        )
        thief.cookies.set(REFRESH_COOKIE, forged, domain="api.test", path="/auth")

        refused = await thief.post("/auth/refresh")
        assert refused.status_code == 401
        assert refused.json()["detail"] == "Invalid refresh token"
        assert not thief.cookies.get(REFRESH_COOKIE)

        # The laptop's session was neither replaced nor rotated away.
        assert await session_of(deployment, user_id) == live_session
        assert (await laptop.post("/auth/refresh")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("tossed_first", [False, True], ids=["tossed-last", "tossed-first"])
async def test_a_refresh_with_two_refresh_cookies_signs_in_as_neither(
    deployment: Deployment,
    tossed_first: bool,
) -> None:
    # A sibling host of the parent domain can add a second cookie with the
    # refresh cookie's name; the browser then sends both.
    victim_id = await add_user(deployment, "casey")
    attacker_id = await add_user(deployment, "mallory")
    async with browser(deployment) as victim, browser(deployment) as attacker:
        await sign_in(victim, "casey")
        await sign_in(attacker, "mallory")
        victim_session = await session_of(deployment, victim_id)
        attacker_session = await session_of(deployment, attacker_id)
        own = f"{REFRESH_COOKIE}={victim.cookies.get(REFRESH_COOKIE)}"
        tossed = f"{REFRESH_COOKIE}={attacker.cookies.get(REFRESH_COOKIE)}"
        pair = [tossed, own] if tossed_first else [own, tossed]

        refused = await victim.post(
            "/auth/refresh", headers={"Cookie": "; ".join(pair)}
        )
        assert refused.status_code == 401

        # What the browser holds after applying the refusal's Set-Cookie: a
        # host-only clear would drop only its own cookie and leave the tossed
        # one, which must not then refresh into the attacker's session.
        cleared = f'{REFRESH_COOKIE}=""' in refused.headers.get("set-cookie", "")
        surviving = [tossed] if cleared else pair
        again = await victim.post(
            "/auth/refresh", headers={"Cookie": "; ".join(surviving)}
        )
        assert again.status_code == 401, again.json()
        assert refused.json()["detail"]["code"] == "refresh_cookie_ambiguous"
        assert refused.headers["cache-control"] == "no-store"

        # Neither family rotated: each one's own cookie still refreshes.
        assert await session_of(deployment, victim_id) == victim_session
        assert await session_of(deployment, attacker_id) == attacker_session
        alone = await victim.post("/auth/refresh", headers={"Cookie": own})
        assert alone.status_code == 200
        me = await victim.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {alone.json()['access_token']}"},
        )
        assert me.json()["username"] == "casey"


@pytest.mark.asyncio
@pytest.mark.parametrize("tossed_first", [False, True], ids=["tossed-last", "tossed-first"])
@pytest.mark.parametrize("route", ["/auth/logout", "/auth/revoke-all"])
async def test_a_logout_with_two_refresh_cookies_leaves_neither_alive(
    deployment: Deployment,
    tossed_first: bool,
    route: str,
) -> None:
    # Logout clears only this host's cookies. If it revoked only one of two
    # refresh cookies, the tossed one could survive alone in the jar and the
    # next refresh would sign the victim in to the attacker's account.
    await add_user(deployment, "casey")
    await add_user(deployment, "mallory")
    async with browser(deployment) as victim, browser(deployment) as attacker:
        access = await sign_in(victim, "casey")
        await sign_in(attacker, "mallory")
        own = f"{REFRESH_COOKIE}={victim.cookies.get(REFRESH_COOKIE)}"
        tossed = f"{REFRESH_COOKIE}={attacker.cookies.get(REFRESH_COOKIE)}"
        hint = f"{REFRESH_COOKIE}_family={victim.cookies.get(f'{REFRESH_COOKIE}_family')}"
        pair = [tossed, own] if tossed_first else [own, tossed]

        logged_out = await victim.post(
            route,
            headers={
                "Cookie": "; ".join([*pair, hint]),
                "Authorization": f"Bearer {access}",
            },
        )
        assert logged_out.status_code == 200

        cleared = f'{REFRESH_COOKIE}=""' in logged_out.headers.get("set-cookie", "")
        surviving = [tossed] if cleared else pair
        for cookie in surviving:
            refreshed = await victim.post("/auth/refresh", headers={"Cookie": cookie})
            assert refreshed.status_code == 401, refreshed.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("tossed_first", [False, True], ids=["tossed-last", "tossed-first"])
@pytest.mark.parametrize("route", ["/auth/logout", "/auth/revoke-all"])
async def test_a_logout_with_two_family_hints_leaves_neither_family_alive(
    deployment: Deployment,
    tossed_first: bool,
    route: str,
) -> None:
    # The family hint outlives its refresh cookie, so a logout can carry
    # hints alone, and a sibling host can toss in a second one. The clear
    # reaches only this host's cookies: a family left live behind either
    # hint keeps its refresh cookie working.
    await add_user(deployment, "casey")
    await add_user(deployment, "mallory")
    family = f"{REFRESH_COOKIE}_family"
    async with browser(deployment) as victim, browser(deployment) as attacker:
        access = await sign_in(victim, "casey")
        await sign_in(attacker, "mallory")
        own_refresh = f"{REFRESH_COOKIE}={victim.cookies.get(REFRESH_COOKIE)}"
        tossed_refresh = f"{REFRESH_COOKIE}={attacker.cookies.get(REFRESH_COOKIE)}"
        own_hint = f"{family}={victim.cookies.get(family)}"
        tossed_hint = f"{family}={attacker.cookies.get(family)}"
        hints = [tossed_hint, own_hint] if tossed_first else [own_hint, tossed_hint]

        logged_out = await victim.post(
            route,
            headers={"Cookie": "; ".join(hints), "Authorization": f"Bearer {access}"},
        )
        assert logged_out.status_code == 200

        for cookie in (own_refresh, tossed_refresh):
            refreshed = await victim.post("/auth/refresh", headers={"Cookie": cookie})
            assert refreshed.status_code == 401, refreshed.json()


@pytest.mark.asyncio
async def test_expired_browser_session_ends_its_access_token(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        token = await sign_in(tab, "casey")
        async with deployment.sessions() as db:
            await db.execute(
                update(BrowserSession)
                .where(BrowserSession.user_id == user_id)
                .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
            )
            await db.commit()

        # The access JWT itself is minutes away from its own expiry.
        assert await statuses(api, token) == (401, 401)


@pytest.mark.asyncio
async def test_access_token_naming_another_users_session_is_rejected(
    deployment: Deployment,
) -> None:
    casey = await add_user(deployment, "casey")
    jordan = await add_user(deployment, "jordan")
    async with (
        browser(deployment) as casey_tab,
        browser(deployment) as jordan_tab,
        browser(deployment) as api,
    ):
        await sign_in(casey_tab, "casey")
        jordan_token = await sign_in(jordan_tab, "jordan")
        crossed = make_access_token(
            deployment.security,
            jordan,
            session_id=await session_of(deployment, casey),
        )

        assert await statuses(api, jordan_token) == (200, 200)
        assert await statuses(api, crossed) == (401, 401)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session_id",
    (uuid7(), "not-a-session", ""),
    ids=("unknown", "malformed", "empty"),
)
async def test_access_token_naming_an_unknown_session_is_rejected(
    deployment: Deployment,
    session_id: UUID | str,
) -> None:
    user_id = await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        # The user does have a live session, just not the one named.
        await sign_in(tab, "casey")
        forged = make_access_token(
            deployment.security,
            user_id,
            session_id=session_id,
        )

        assert await statuses(api, forged) == (401, 401)


@pytest.mark.asyncio
async def test_refresh_rotation_keeps_the_session_and_its_access_tokens(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        issued = await sign_in(tab, "casey")
        refreshed = await tab.post("/auth/refresh")
        assert refreshed.status_code == 200
        rotated = refreshed.json()["access_token"]

        assert await statuses(api, rotated) == (200, 200)
        # Rotation replaces the refresh credential, not the session: the
        # earlier access token stays valid until its own expiry...
        assert await statuses(api, issued) == (200, 200)

        assert (await tab.post("/auth/logout")).status_code == 200
        # ...and both end with the session.
        assert await statuses(api, issued) == (401, 401)
        assert await statuses(api, rotated) == (401, 401)


@pytest.mark.asyncio
async def test_refresh_reuse_detection_ends_the_familys_access_tokens(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        first_access = await sign_in(tab, "casey")
        first_refresh = tab.cookies.get(REFRESH_COOKIE)
        assert first_refresh
        rotated = await tab.post("/auth/refresh")
        assert rotated.status_code == 200
        second_access = rotated.json()["access_token"]

        async with browser(deployment) as thief:
            thief.cookies.set(
                REFRESH_COOKIE,
                first_refresh,
                domain="api.test",
                path="/auth",
            )
            assert (await thief.post("/auth/refresh")).status_code == 401

        assert await statuses(api, first_access) == (401, 401)
        assert await statuses(api, second_access) == (401, 401)


@pytest.mark.asyncio
async def test_session_less_access_token_is_refused_until_the_cookie_refresh(
    deployment: Deployment,
) -> None:
    user_id = await add_user(deployment, "casey")
    async with browser(deployment) as tab, browser(deployment) as api:
        await sign_in(tab, "casey")
        # What a tab still holds from before the upgrade: no session claim.
        pre_upgrade = make_access_token(deployment.security, user_id)

        assert await statuses(api, pre_upgrade) == (401, 401)

        # The SPA answers a 401 with one cookie refresh and a retry.
        refreshed = await tab.post("/auth/refresh")
        assert refreshed.status_code == 200
        assert await statuses(api, refreshed.json()["access_token"]) == (200, 200)


@pytest.mark.asyncio
async def test_api_tokens_need_no_browser_session(deployment: Deployment) -> None:
    user_id = await add_user(deployment, "casey")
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

    async with browser(deployment) as api:
        response = await api.get("/notes", headers={"X-API-Token": "test_secret"})

    assert response.status_code == 200
    assert response.json() == {"owner": str(user_id)}


@pytest.mark.asyncio
async def test_authenticated_request_reads_user_and_session_in_one_statement(
    deployment: Deployment,
) -> None:
    await add_user(deployment, "casey")
    statements: list[str] = []

    def record(_connection, _cursor, statement, *_args) -> None:
        statements.append(statement)

    async with browser(deployment) as tab, browser(deployment) as api:
        token = await sign_in(tab, "casey")
        event.listen(deployment.engine.sync_engine, "before_cursor_execute", record)
        try:
            response = await api.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
        finally:
            event.remove(
                deployment.engine.sync_engine,
                "before_cursor_execute",
                record,
            )

    assert response.status_code == 200
    assert len(statements) == 1


@pytest.mark.asyncio
async def test_stateless_token_pairs_keep_accepting_session_less_tokens(
    tmp_path: Path,
) -> None:
    deployment = await deploy(tmp_path, browser_sessions=False)
    try:
        user_id = await add_user(deployment, "casey")
        async with browser(deployment) as api:
            login = await api.post(
                "/auth/login",
                json={"username": "casey", "password": PASSWORD},
            )
            assert login.status_code == 200
            assert set(login.json()) == {"access_token", "refresh_token"}

            assert await statuses(api, login.json()["access_token"]) == (200, 200)
            assert await statuses(
                api,
                make_access_token(deployment.security, user_id),
            ) == (200, 200)
    finally:
        await deployment.engine.dispose()


def unbuilt_dependencies(browser_session_model: type | None):
    """Dependencies for a wiring check; no request ever reaches the database."""
    return create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=async_sessionmaker(),
        security=SecurityConfig(secret=SECRET),
        browser_session_model=browser_session_model,
    )


def bundle_for(dependencies, browser_session_model: type | None):
    return create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=(
            BrowserSessionConfig(
                public_origin=ORIGIN,
                session_model=browser_session_model,
            )
            if browser_session_model is not None
            else None
        ),
    )


def test_browser_sessions_refuse_dependencies_that_ignore_them() -> None:
    with pytest.raises(ValueError, match="create_backend_dependencies"):
        bundle_for(unbuilt_dependencies(None), BrowserSession)


def test_browser_sessions_refuse_an_unbound_domain_dependency() -> None:
    mixed = replace(
        unbuilt_dependencies(BrowserSession),
        get_current_user=unbuilt_dependencies(None).get_current_user,
    )

    with pytest.raises(ValueError, match="dependencies.get_current_user"):
        bundle_for(mixed, BrowserSession)


def test_browser_sessions_refuse_dependencies_bound_to_another_model() -> None:
    with pytest.raises(ValueError, match="OtherBrowserSession"):
        bundle_for(unbuilt_dependencies(OtherBrowserSession), BrowserSession)


def test_stateless_token_pair_refuses_session_bound_dependencies() -> None:
    with pytest.raises(ValueError, match="no browser session is configured"):
        bundle_for(unbuilt_dependencies(BrowserSession), None)


class UpdateMe(BaseModel):
    email: str | None = None


def test_auth_router_refuses_an_unbound_kit_dependency_for_browser_sessions() -> None:
    security = SecurityConfig(secret=SECRET)

    async def get_db():
        raise AssertionError("wiring checks never open a database session")
        yield

    unbound = make_get_current_user(User, get_db, security)

    with pytest.raises(ValueError, match="make_get_current_user"):
        create_auth_router(
            AuthConfig(
                user_model=User,
                get_db=get_db,
                get_current_user=unbound,
                security=security,
                user_out_fn=lambda user: {"id": user.id},
                update_me_schema=UpdateMe,
                apply_update_fn=lambda _user, _payload: None,
                browser_session=BrowserSessionConfig(
                    public_origin=ORIGIN,
                    session_model=BrowserSession,
                ),
            )
        )
