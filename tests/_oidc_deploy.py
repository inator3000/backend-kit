"""An application with single sign-on against ``FakeOidcProvider``."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    AdminUserFieldsMixin,
    Bootstrap,
    BrowserSessionConfig,
    BrowserSessionSignInMixin,
    CreatedAtMixin,
    InviteCodeHintMixin,
    KitSettingMixin,
    SecurityConfig,
    UUIDv7AuthUserMixin,
    UUIDv7BrowserSessionMixin,
    UUIDv7InviteCodeMixin,
    UUIDv7PrimaryKeyMixin,
    create_auth_bundle,
    create_backend_dependencies,
    setup_inator_app,
    uuid7_foreign_key,
)
from inator_backend_kit.oidc import (
    BrowserSessionOidcMixin,
    OidcConfig,
    OidcIdentityPictureMixin,
    ProviderSettings,
    UUIDv7OidcIdentityMixin,
)
from inator_backend_kit.oidc.testing import FakeOidcProvider
from inator_backend_kit.avatars import (
    AvatarRouterConfig,
    UUIDv7UserAvatarMixin,
    avatar_me_extra,
    create_avatar_router,
)
from inator_backend_kit.preferences import (
    PreferencesRouterConfig,
    UUIDv7UserPreferencesMixin,
    create_preferences_router,
    preferences_me_extra,
)
from sqlalchemy import String


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, AdminUserFieldsMixin, Base):
    __tablename__ = "users"


class BrowserSession(UUIDv7BrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


class SsoBrowserSession(
    UUIDv7BrowserSessionMixin, BrowserSessionSignInMixin, BrowserSessionOidcMixin, Base
):
    """A session table that records how it signed in and the provider's
    session, as applications' do."""

    __tablename__ = "sso_browser_sessions"


class Invite(UUIDv7InviteCodeMixin, InviteCodeHintMixin, Base):
    __tablename__ = "invite_codes"


class Setting(KitSettingMixin, Base):
    __tablename__ = "kit_settings"


class OidcIdentity(UUIDv7OidcIdentityMixin, OidcIdentityPictureMixin, Base):
    __tablename__ = "oidc_identities"


class UserAvatar(UUIDv7UserAvatarMixin, Base):
    __tablename__ = "user_avatars"


class UserPreferences(UUIDv7UserPreferencesMixin, Base):
    __tablename__ = "user_preferences"


class ApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "api_tokens"

    user_id: Mapped[UUID] = uuid7_foreign_key("users.id", ondelete="CASCADE")
    name: Mapped[str] = mapped_column(String(128))
    prefix: Mapped[str] = mapped_column(String(8))
    last4: Mapped[str] = mapped_column(String(8))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)


SECRET = "test-secret-that-is-at-least-32-bytes-long"
ORIGIN = "https://spa.test"
PASSWORD = "correct horse battery"
BOOTSTRAP_CODE = "first-account-code-7d1f"
SLUG = "sso"
START = f"/api/auth/oidc/{SLUG}/start"


@dataclass
class SsoApp:
    app: FastAPI
    idp: FakeOidcProvider
    sessions: async_sessionmaker
    engine: AsyncEngine | None = None
    oidc: OidcConfig | None = None

    def client(self, address: str = "203.0.113.10") -> AsyncClient:
        return AsyncClient(
            transport=ASGITransport(app=self.app, client=(address, 40000)),
            base_url=ORIGIN,
            headers={"Origin": ORIGIN},
        )


async def deploy(
    tmp_path: Path,
    *,
    idp: FakeOidcProvider | None = None,
    client_secret: str | None = None,
    configured: bool = True,
    enabled: bool = True,
    registration: bool = False,
    password_login: bool = True,
    database_url: str | None = None,
    session_model: type = BrowserSession,
    label: str = "Authentik",
    avatars: bool = False,
    identity_model: type = OidcIdentity,
    avatar_source: bool = True,
    preferences: bool = False,
    after_register_fn: Any = None,
    **oidc_options: Any,
) -> SsoApp:
    """The application as the environment would configure it (``settings``),
    on SQLite in ``tmp_path`` unless ``database_url`` names another database.

    ``avatars`` adds the account pictures (``avatar_model``, the avatar
    routes and ``avatar``, ``avatar_source`` and ``avatar_sso_label`` in
    ``/auth/me``; ``avatar_source=False`` leaves the last two out);
    ``preferences`` adds the date preferences (``PATCH /auth/preferences``,
    ``preferences`` in ``/auth/me`` through ``preferences_me_extra``);
    ``after_register_fn`` goes to ``create_auth_bundle``;
    ``oidc_options`` go to the ``OidcConfig``."""

    idp = idp or FakeOidcProvider(client_secret=client_secret)
    provider = (
        ProviderSettings(
            slug=SLUG, label=label, issuer=idp.issuer,
            client_id=idp.client_id, enabled=enabled,
        )
        if configured
        else None
    )
    engine = create_async_engine(database_url or f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = create_backend_dependencies(
        user_model=User,
        token_model=ApiToken,
        session_factory=sessions,
        security=SecurityConfig(secret=SECRET),
        browser_session_model=session_model,
    )
    oidc = OidcConfig(
        identity_model=identity_model, provider=provider, client_secret=client_secret,
        registration=registration, password_login=password_login, transport=idp.transport,
        **oidc_options,
    )
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies,
        token_prefix="test_",
        browser_session=BrowserSessionConfig(
            cookie_path="/api/auth", public_origin=ORIGIN, session_model=session_model
        ),
        setting_model=Setting,
        bootstrap=Bootstrap(code=BOOTSTRAP_CODE),
        registration_rate_limit_per_minute=None,
        login_rate_limit_per_minute=1000,
        after_register_fn=after_register_fn,
        avatar_model=UserAvatar if avatars else None,
        me_extra_fn=_me_extra(
            avatar_me_extra(UserAvatar, oidc=oidc if avatar_source else None) if avatars else None,
            preferences,
        ),
        oidc=oidc,
    )
    app = FastAPI()
    setup_inator_app(
        app, auth=bundle, get_db=dependencies.get_db, invite_model=Invite,
        log_prefix="[test]", static_dir="/nonexistent",
    )
    if avatars:
        app.include_router(
            create_avatar_router(AvatarRouterConfig(
                model=UserAvatar, get_db=dependencies.get_db,
                get_current_user=dependencies.get_current_user,
            )),
            prefix="/api",
        )
    if preferences:
        app.include_router(
            create_preferences_router(PreferencesRouterConfig(
                model=UserPreferences, get_db=dependencies.get_db,
                get_current_user=dependencies.get_current_user,
            )),
            prefix="/api",
        )
    return SsoApp(app=app, idp=idp, sessions=sessions, engine=engine, oidc=oidc)


def _me_extra(inner: Any, preferences: bool) -> Any:
    return preferences_me_extra(UserPreferences, inner) if preferences else inner


def bearer(response: Response) -> dict[str, str]:
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def first_admin(http: AsyncClient, username: str = "jordan") -> dict[str, str]:
    response = await http.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD, "invite_code": BOOTSTRAP_CODE},
    )
    assert response.status_code == 200, response.text
    return bearer(response)


async def invited(sso: SsoApp, admin: dict[str, str], username: str) -> dict[str, str]:
    async with sso.client() as http:
        code = (await http.post("/api/invites", json={}, headers=admin)).json()["code"]
    async with sso.client("203.0.113.77") as other:
        response = await other.post(
            "/api/auth/register",
            json={"username": username, "password": PASSWORD, "invite_code": code},
        )
        assert response.status_code == 200, response.text
        return bearer(response)


def landing(response: Response) -> tuple[str, dict[str, str]]:
    """Where a 303 sends the browser: (path, query)."""

    assert response.status_code == 303, response.text
    target = urlsplit(response.headers["location"])
    assert f"{target.scheme}://{target.netloc}" == ORIGIN
    return target.path, {k: v[0] for k, v in parse_qs(target.query).items()}


async def sso_round_trip(
    http: AsyncClient, idp: FakeOidcProvider, *, start: str = START, **identity: Any
) -> Response:
    """Start, sign in at the provider, come back: the callback's response."""

    started = await http.get(start)
    assert started.status_code == 302, started.text
    return await http.get(idp.authorize(started.headers["location"], **identity))


async def link(
    http: AsyncClient, headers: dict[str, str], idp: FakeOidcProvider, **identity: Any
) -> Response:
    started = await http.post(
        f"/api/auth/oidc/{SLUG}/link", json={"current_password": PASSWORD}, headers=headers
    )
    assert started.status_code == 200, started.text
    return await http.get(idp.authorize(started.json()["authorize_url"], **identity))


async def refreshed_user(http: AsyncClient) -> dict[str, Any] | None:
    """Who the browser's refresh cookie signs in, or None."""

    refreshed = await http.post("/api/auth/refresh")
    if refreshed.status_code != 200:
        return None
    return (await http.get("/api/auth/me", headers=bearer(refreshed))).json()
