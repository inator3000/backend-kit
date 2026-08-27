"""Plug-and-play /auth router factory.

A project provides its User + InviteCode models plus tiny adapter
functions for the user→dict serialization and the partial-update
payload, and gets back a fully-wired APIRouter with:

  POST /auth/register    — username + password + invite_code → tokens
  POST /auth/login       — username + password               → tokens
  POST /auth/refresh     — refresh_token                       → tokens
  GET  /auth/me          — current user
  PATCH /auth/me         — update mutable fields

Invites can be disabled by passing `invite_model=None` (open signup).
Callers must explicitly choose either the legacy JSON bearer-refresh contract
or a `BrowserSessionConfig` with an HttpOnly refresh cookie plus memory-only
access-token contract.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from math import ceil
from time import monotonic
from typing import Annotated, Any, Callable, Literal, Optional
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security
from fastapi.security import APIKeyCookie
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .security import (
    PasswordWorkLimiter,
    SecurityConfig,
    hash_password,
    verify_password,
    make_access_token,
    make_refresh_token,
    make_session_family_hint,
    decode_token,
)
from .api_models import AuthAccessTokenOut, AuthTokensOut
from .ids import EntityId, EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .database_errors import is_unique_violation
from .persistence import commit_or_409
from .rate_limit import (
    ClientKeyResolver,
    SlidingWindowRateLimiter,
    request_client_host,
)


USERNAME_MIN_LENGTH = 2
USERNAME_MAX_LENGTH = 64
USERNAME_PATTERN = r"^[a-z0-9](?:[a-z0-9._-]*[a-z0-9])$"
PASSWORD_MIN_LENGTH = 6
BCRYPT_PASSWORD_MAX_BYTES = 72
REFRESH_TOKEN_MAX_LENGTH = 4096
INVITE_CODE_MAX_LENGTH = 64
AUTH_PROFILE_FIELD_MAX_LENGTHS = {
    "email": 255,
    "avatar_url": 2048,
    "locale": 16,
}
REGISTRATION_RATE_LIMIT_WINDOW_SECONDS = 60.0
_COOKIE_NAME_PATTERN = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
logger = logging.getLogger(__name__)


def _normalize_browser_origin(origin: str) -> str:
    if not isinstance(origin, str):
        raise TypeError("Browser session origins must be strings")
    if not origin or origin != origin.strip():
        raise ValueError(
            "Browser session origins must be non-empty and have no whitespace"
        )
    try:
        parsed = urlsplit(origin)
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid browser session origin: {origin!r}") from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "Browser session origins must be exact http(s) origins without "
            f"a path: {origin!r}"
        )
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    default_port = 80 if scheme == "http" else 443
    authority = host if port in {None, default_port} else f"{host}:{port}"
    return f"{scheme}://{authority}"


def _is_local_browser_host(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError:
        address = None
    if address is not None:
        return address.is_loopback or address.is_private or address.is_link_local
    if normalized.isdigit() or (
        normalized.startswith("0x")
        and len(normalized) > 2
        and all(character in "0123456789abcdef" for character in normalized[2:])
    ):
        return False
    return (
        normalized == "localhost"
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
        or normalized == "home.arpa"
        or normalized.endswith(".home.arpa")
        or "." not in normalized
    )


def _require_local_http_origin(origin: str) -> None:
    parsed = urlsplit(origin)
    if parsed.scheme == "http" and not _is_local_browser_host(parsed.hostname or ""):
        raise ValueError(
            "Insecure browser session HTTP origins must use a local/LAN host"
        )


@dataclass(frozen=True)
class BrowserSessionConfig:
    """Opt-in HttpOnly refresh-cookie contract for browser applications.

    The access JWT remains a response-body bearer token and should be kept in
    browser memory. The refresh JWT is only delivered through an HttpOnly
    cookie scoped to the auth endpoint prefix.

    Production defaults are intentionally strict. Local HTTP development must
    explicitly set both ``secure=False`` and ``allow_insecure_dev=True`` so a
    production deployment cannot silently weaken the cookie through one flag.
    """

    cookie_name: str = "inator_refresh_token"
    cookie_path: str = "/api/auth"
    secure: bool = True
    allow_insecure_dev: bool = False
    same_site: Literal["strict", "lax"] = "strict"
    allowed_origins: tuple[str, ...] = ()
    public_origin: str | None = None
    session_model: type | None = None
    allow_legacy_body_refresh: bool = False
    family_cookie_name: str | None = None
    family_cookie_grace: timedelta = timedelta(minutes=5)
    cleanup_interval: timedelta | None = timedelta(minutes=15)
    cleanup_retention: timedelta = timedelta(days=7)
    cleanup_batch_size: int = 500

    def __post_init__(self) -> None:
        if not _COOKIE_NAME_PATTERN.fullmatch(self.cookie_name):
            raise ValueError("cookie_name must be a valid HTTP cookie name")
        family_cookie_name = self.family_cookie_name or f"{self.cookie_name}_family"
        if not _COOKIE_NAME_PATTERN.fullmatch(family_cookie_name):
            raise ValueError("family_cookie_name must be a valid HTTP cookie name")
        if family_cookie_name == self.cookie_name:
            raise ValueError("family_cookie_name must differ from cookie_name")
        object.__setattr__(self, "family_cookie_name", family_cookie_name)
        if self.family_cookie_grace <= timedelta(0):
            raise ValueError("family_cookie_grace must be positive")
        if self.cleanup_interval is not None and self.cleanup_interval <= timedelta(0):
            raise ValueError("cleanup_interval must be positive or None")
        if self.cleanup_retention <= timedelta(0):
            raise ValueError("cleanup_retention must be positive")
        if (
            isinstance(self.cleanup_batch_size, bool)
            or not 1 <= self.cleanup_batch_size <= 10_000
        ):
            raise ValueError("cleanup_batch_size must be between 1 and 10000")
        if not self.cookie_path.startswith("/") or self.cookie_path.endswith("/"):
            raise ValueError(
                "cookie_path must be an absolute path without a trailing slash"
            )
        if not self.secure and not self.allow_insecure_dev:
            raise ValueError("Insecure refresh cookies require allow_insecure_dev=True")
        if self.same_site not in {"strict", "lax"}:
            raise ValueError("same_site must be 'strict' or 'lax'")
        normalized_allowed_origins = tuple(
            dict.fromkeys(map(_normalize_browser_origin, self.allowed_origins))
        )
        if self.secure and any(
            not origin.startswith("https://") for origin in normalized_allowed_origins
        ):
            raise ValueError("Secure browser session allowed_origins must use HTTPS")
        if not self.secure:
            for origin in normalized_allowed_origins:
                _require_local_http_origin(origin)
        object.__setattr__(
            self,
            "allowed_origins",
            normalized_allowed_origins,
        )
        if self.public_origin is not None:
            normalized_public_origin = _normalize_browser_origin(self.public_origin)
            if self.secure and not normalized_public_origin.startswith("https://"):
                raise ValueError(
                    "A secure browser session public_origin must use HTTPS"
                )
            if not self.secure:
                _require_local_http_origin(normalized_public_origin)
            object.__setattr__(self, "public_origin", normalized_public_origin)


def _browser_session_bool_env(
    source: Mapping[str, str],
    name: str,
) -> bool:
    raw = source.get(name)
    if raw is None:
        return False
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be an explicit boolean")


def browser_session_config_from_env(
    *,
    default_public_origin: str,
    environ: Mapping[str, str] | None = None,
    **config: Any,
) -> BrowserSessionConfig:
    """Build the browser-session contract from the shared environment.

    Secure HTTPS cookies remain the default. Plain HTTP is accepted only when
    ``BROWSER_SESSION_ALLOW_INSECURE=1`` accompanies an exact local/LAN
    ``BROWSER_SESSION_PUBLIC_ORIGIN``. Cookie security fields are owned by this
    loader so callers cannot accidentally override the environment contract.
    """

    reserved = {"public_origin", "secure", "allow_insecure_dev"} & config.keys()
    if reserved:
        names = ", ".join(sorted(reserved))
        raise TypeError(f"browser session environment owns: {names}")

    source = os.environ if environ is None else environ
    public_origin = source.get(
        "BROWSER_SESSION_PUBLIC_ORIGIN",
        default_public_origin,
    )
    normalized_origin = _normalize_browser_origin(public_origin)
    allow_insecure = _browser_session_bool_env(
        source,
        "BROWSER_SESSION_ALLOW_INSECURE",
    )
    parsed = urlsplit(normalized_origin)

    if allow_insecure:
        if "BROWSER_SESSION_PUBLIC_ORIGIN" not in source:
            raise ValueError(
                "BROWSER_SESSION_ALLOW_INSECURE requires an explicit "
                "BROWSER_SESSION_PUBLIC_ORIGIN"
            )
        if parsed.scheme != "http":
            raise ValueError(
                "BROWSER_SESSION_ALLOW_INSECURE requires an exact local/LAN "
                "http BROWSER_SESSION_PUBLIC_ORIGIN"
            )
    elif parsed.scheme != "https":
        raise ValueError(
            "HTTP browser sessions require BROWSER_SESSION_ALLOW_INSECURE=1"
        )

    return BrowserSessionConfig(
        public_origin=normalized_origin,
        secure=not allow_insecure,
        allow_insecure_dev=allow_insecure,
        **config,
    )


@dataclass
class AuthConfig:
    """Project-specific glue for the auth router.

    user_model:        SQLAlchemy User class. Must expose `id`, `username`,
                       `password_hash`. Optional: `email`.
    get_db:            FastAPI dependency yielding an AsyncSession.
    get_current_user:  FastAPI dependency yielding the User instance.
    security:          SecurityConfig (JWT secret + TTLs).
    user_out_fn:       (user) -> dict — serializer for /me responses.
    update_me_schema:  Pydantic BaseModel class describing PATCH /me body.
    apply_update_fn:   (user, payload) -> None — mutates user in-place.
    invite_model:      SQLAlchemy InviteCode class (or None to disable invites).
                       If set, must expose `code`, `used_at`, `used_by_user_id`.
    extra_register_fields: list of attr names on `RegisterIn` to forward
                       to `User(...)` constructor (e.g. ["email"]).
    after_register_fn: optional async `(user, db)` hook run after the User has
                       an ID but before the registration transaction commits.
    me_extra_fn:       optional async `(user, db) -> dict` merged into GET and
                       PATCH `/me` responses (for example workspace context).
    me_response_model: optional Pydantic response model for GET/PATCH `/me`.
                       The high-level wiring creates this dynamically.
    registration_rate_limit_per_minute:
                       maximum registration attempts accepted from one client
                       in a rolling minute. Set to `None` or `0` to disable.
    registration_rate_limit_max_clients:
                       maximum number of client buckets retained in memory.
    login_rate_limit_per_minute:
                       maximum login attempts accepted from one client in a
                       rolling minute. Set to `None` or `0` to disable.
    refresh_rate_limit_per_minute:
                       maximum refresh attempts accepted from one client in a
                       rolling minute. Set to `None` or `0` to disable.
    rate_limit_client_key:
                       resolves the limiter key from a request. The default
                       uses ASGI `request.client`, which requires trusted proxy
                       handling to be configured at the server boundary.
    browser_session:   opt-in stateful HttpOnly refresh-cookie mode. When
                       enabled, register/login/refresh return only an access
                       JWT, refresh atomically rotates the persisted session
                       family, and logout endpoints revoke persisted sessions.
    password_work_limiter:
                       shared bounded executor gate for bcrypt. Reuse this
                       object from application-owned password-reset routes.
    """

    user_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    security: SecurityConfig
    user_out_fn: Callable[[Any], dict]
    update_me_schema: type[BaseModel]
    apply_update_fn: Callable[[Any, BaseModel], None]
    invite_model: Optional[type] = None
    extra_register_fields: list[str] = field(default_factory=lambda: ["email"])
    id_parser: EntityIdParser | None = None
    after_register_fn: Optional[Callable[[Any, AsyncSession], Awaitable[Any]]] = None
    me_extra_fn: Optional[Callable[[Any, AsyncSession], Awaitable[dict[str, Any]]]] = (
        None
    )
    me_response_model: type[BaseModel] | None = None
    registration_rate_limit_per_minute: int | None = 10
    registration_rate_limit_max_clients: int = 4096
    login_rate_limit_per_minute: int | None = 30
    refresh_rate_limit_per_minute: int | None = 120
    rate_limit_client_key: ClientKeyResolver = request_client_host
    browser_session: BrowserSessionConfig | None = None
    password_work_limiter: PasswordWorkLimiter = field(
        default_factory=PasswordWorkLimiter
    )


async def cleanup_browser_sessions(
    session_model: type,
    db: AsyncSession,
    *,
    retention: timedelta,
    batch_size: int,
    now: datetime | None = None,
) -> int:
    """Delete one bounded batch of expired or long-revoked session families.

    Applications should index ``expires_at`` and ``revoked_at`` as provided by
    the browser-session model mixins. Candidate IDs are selected through those
    two indexes independently, then deleted in one bounded statement.
    """

    if retention <= timedelta(0):
        raise ValueError("retention must be positive")
    if isinstance(batch_size, bool) or not 1 <= batch_size <= 10_000:
        raise ValueError("batch_size must be between 1 and 10000")
    resolved_now = now or datetime.now(timezone.utc)
    if resolved_now.tzinfo is None or resolved_now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    cutoff = resolved_now.astimezone(timezone.utc) - retention

    expired_ids = list(
        (
            await db.execute(
                select(session_model.id)
                .where(session_model.expires_at <= cutoff)
                .order_by(session_model.expires_at, session_model.id)
                .limit(batch_size)
            )
        )
        .scalars()
        .all()
    )
    candidate_ids = expired_ids
    remaining = batch_size - len(candidate_ids)
    if remaining:
        revoked_query = (
            select(session_model.id)
            .where(
                session_model.revoked_at.is_not(None),
                session_model.revoked_at <= cutoff,
            )
            .order_by(session_model.revoked_at, session_model.id)
            .limit(remaining)
        )
        if candidate_ids:
            revoked_query = revoked_query.where(session_model.id.not_in(candidate_ids))
        candidate_ids.extend(list((await db.execute(revoked_query)).scalars().all()))

    if candidate_ids:
        await db.execute(
            delete(session_model)
            .where(session_model.id.in_(candidate_ids))
            .execution_options(synchronize_session=False)
        )
    return len(candidate_ids)


class _RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=REFRESH_TOKEN_MAX_LENGTH)


_AccessTokenOut = AuthAccessTokenOut
_TokenOut = AuthTokensOut


class _LogoutOut(BaseModel):
    ok: Literal[True]


class _RegistrationRateLimiter(SlidingWindowRateLimiter):
    """Compatibility wrapper around the public bounded limiter."""

    def __init__(
        self,
        *,
        limit: int,
        max_clients: int,
        key_resolver: ClientKeyResolver = request_client_host,
    ) -> None:
        super().__init__(
            limit=limit,
            window_seconds=REGISTRATION_RATE_LIMIT_WINDOW_SECONDS,
            max_keys=max_clients,
            key_resolver=key_resolver,
            detail="Too many registration attempts",
            clock=lambda: monotonic(),
        )


def _canonicalize_username_input(value: Any) -> Any:
    """Canonicalize a registration username before Pydantic constraints."""

    return value.strip().lower() if isinstance(value, str) else value


def _validate_password_bytes(value: str) -> str:
    """Reject passwords that bcrypt 5 cannot hash without truncation."""

    if len(value.encode("utf-8")) > BCRYPT_PASSWORD_MAX_BYTES:
        raise ValueError(
            f"Password must be at most {BCRYPT_PASSWORD_MAX_BYTES} UTF-8 bytes"
        )
    return value


_RegisterUsername = Annotated[
    str,
    Field(
        min_length=USERNAME_MIN_LENGTH,
        max_length=USERNAME_MAX_LENGTH,
        pattern=USERNAME_PATTERN,
    ),
    BeforeValidator(_canonicalize_username_input),
]
_RegisterPassword = Annotated[
    str,
    Field(min_length=PASSWORD_MIN_LENGTH, max_length=BCRYPT_PASSWORD_MAX_BYTES),
    AfterValidator(_validate_password_bytes),
]
_LoginUsername = Annotated[
    str,
    Field(min_length=USERNAME_MIN_LENGTH, max_length=USERNAME_MAX_LENGTH),
    BeforeValidator(_canonicalize_username_input),
]
_LoginPassword = Annotated[
    str,
    Field(min_length=1, max_length=BCRYPT_PASSWORD_MAX_BYTES),
    AfterValidator(_validate_password_bytes),
]


class _LoginIn(BaseModel):
    username: _LoginUsername
    password: _LoginPassword


def _normalize_username(value: str, *, require_path_safe: bool = False) -> str:
    """Return the canonical, case-insensitive username stored by new users."""

    normalized = value.strip().lower()
    if not USERNAME_MIN_LENGTH <= len(normalized) <= USERNAME_MAX_LENGTH:
        raise HTTPException(
            422,
            f"Username must contain between {USERNAME_MIN_LENGTH} and "
            f"{USERNAME_MAX_LENGTH} characters",
        )
    if require_path_safe and re.fullmatch(USERNAME_PATTERN, normalized) is None:
        raise HTTPException(
            422,
            "Username may contain only letters, numbers, dots, underscores, "
            "and hyphens, and must start and end with a letter or number",
        )
    return normalized


def _build_register_schema(
    extra_fields: list[str], invite_required: bool
) -> type[BaseModel]:
    """Synthesize a RegisterIn pydantic model with the project's optional
    extra fields (e.g. email) tacked on, and `invite_code` only when invites
    are enabled."""
    field_map: dict[str, tuple[type, Any]] = {
        "username": (_RegisterUsername, ...),
        "password": (_RegisterPassword, ...),
    }
    if invite_required:
        field_map["invite_code"] = (
            str,
            Field(..., min_length=1, max_length=INVITE_CODE_MAX_LENGTH),
        )
    for name in extra_fields:
        max_length = AUTH_PROFILE_FIELD_MAX_LENGTHS.get(name)
        field_map[name] = (
            Optional[str],
            Field(default=None, max_length=max_length),
        )

    # pydantic v2: build model dynamically
    from pydantic import create_model

    return create_model("RegisterIn", **{k: (t, d) for k, (t, d) in field_map.items()})


def create_auth_router(cfg: AuthConfig, *, prefix: str = "/auth") -> APIRouter:
    def build_limiter(
        limit: int | None,
        *,
        config_name: str,
        detail: str,
    ) -> SlidingWindowRateLimiter | None:
        if limit is not None and limit < 0:
            raise ValueError(f"{config_name} cannot be negative")
        return (
            SlidingWindowRateLimiter(
                limit=limit,
                window_seconds=60.0,
                max_keys=cfg.registration_rate_limit_max_clients,
                key_resolver=cfg.rate_limit_client_key,
                detail=detail,
            )
            if limit
            else None
        )

    registration_limit = cfg.registration_rate_limit_per_minute
    if registration_limit is not None and registration_limit < 0:
        raise ValueError("registration_rate_limit_per_minute cannot be negative")
    registration_limiter = (
        _RegistrationRateLimiter(
            limit=registration_limit,
            max_clients=cfg.registration_rate_limit_max_clients,
            key_resolver=cfg.rate_limit_client_key,
        )
        if registration_limit
        else None
    )
    login_limiter = build_limiter(
        cfg.login_rate_limit_per_minute,
        config_name="login_rate_limit_per_minute",
        detail="Too many login attempts",
    )
    refresh_limiter = build_limiter(
        cfg.refresh_rate_limit_per_minute,
        config_name="refresh_rate_limit_per_minute",
        detail="Too many refresh attempts",
    )
    RegisterIn = _build_register_schema(
        cfg.extra_register_fields, invite_required=cfg.invite_model is not None
    )
    U = cfg.user_model
    Invite = cfg.invite_model
    parse_user_id = entity_id_parser_for_model(U, cfg.id_parser)
    browser_session = cfg.browser_session
    BrowserSession = (
        browser_session.session_model if browser_session is not None else None
    )
    if browser_session is not None:
        if BrowserSession is None:
            raise ValueError(
                "BrowserSessionConfig.session_model is required for "
                "stateful refresh rotation"
            )
        missing_session_fields = [
            name
            for name in (
                "id",
                "user_id",
                "current_jti_hash",
                "expires_at",
                "revoked_at",
                "updated_at",
            )
            if not hasattr(BrowserSession, name)
        ]
        if missing_session_fields:
            raise ValueError(
                "Browser session model is missing required fields: "
                + ", ".join(missing_session_fields)
            )
        parse_session_id = entity_id_parser_for_model(BrowserSession)
        refresh_cookie_scheme = APIKeyCookie(
            name=browser_session.cookie_name,
            scheme_name="BrowserRefreshCookie",
            auto_error=False,
        )
    else:
        parse_session_id = None
        refresh_cookie_scheme = None

    password_work_limiter = cfg.password_work_limiter
    if not isinstance(password_work_limiter, PasswordWorkLimiter):
        raise TypeError("password_work_limiter must be a PasswordWorkLimiter")

    async def _cleanup_browser_session_batch() -> None:
        if browser_session is None or BrowserSession is None:
            return
        dependency = cfg.get_db()
        close_dependency = getattr(dependency, "aclose", None)
        try:
            async for cleanup_db in dependency:
                try:
                    await cleanup_browser_sessions(
                        BrowserSession,
                        cleanup_db,
                        retention=browser_session.cleanup_retention,
                        batch_size=browser_session.cleanup_batch_size,
                    )
                    await cleanup_db.commit()
                except BaseException:
                    await cleanup_db.rollback()
                    raise
                break
        finally:
            if close_dependency is not None:
                await close_dependency()

    async def _browser_session_cleanup_loop() -> None:
        if browser_session is None or browser_session.cleanup_interval is None:
            return
        interval = browser_session.cleanup_interval.total_seconds()
        while True:
            try:
                await _cleanup_browser_session_batch()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Browser-session cleanup failed")
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def _auth_lifespan(_app: Any) -> AsyncIterator[None]:
        cleanup_task = (
            asyncio.create_task(
                _browser_session_cleanup_loop(),
                name="inator-browser-session-cleanup",
            )
            if browser_session is not None
            and browser_session.cleanup_interval is not None
            else None
        )
        try:
            yield
        finally:
            if cleanup_task is not None:
                cleanup_task.cancel()
                await asyncio.gather(cleanup_task, return_exceptions=True)
            await password_work_limiter.wait_idle()

    router = APIRouter(prefix=prefix, tags=["auth"], lifespan=_auth_lifespan)

    def _tokens(user_id: EntityId) -> _TokenOut:
        return _TokenOut(
            access_token=make_access_token(cfg.security, user_id),
            refresh_token=make_refresh_token(cfg.security, user_id),
        )

    def _request_origin(request: Request) -> str:
        return f"{request.url.scheme}://{request.url.netloc}"

    def _validate_browser_request(request: Request) -> None:
        if browser_session is None:
            return
        origin = request.headers.get("origin")
        if not origin:
            raise HTTPException(403, "Origin header required")
        try:
            normalized = _normalize_browser_origin(origin)
        except TypeError, ValueError:
            raise HTTPException(403, "Origin not allowed")
        allowed = set(browser_session.allowed_origins)
        if browser_session.public_origin is not None:
            allowed.add(browser_session.public_origin)
        else:
            allowed.add(_normalize_browser_origin(_request_origin(request)))
        if normalized not in allowed:
            raise HTTPException(403, "Origin not allowed")

    def _as_utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            # SQLite drops timezone information even for timezone-aware
            # DateTime columns. Values written by the kit are always UTC.
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _new_family_expiry() -> datetime:
        expiry = datetime.now(timezone.utc) + cfg.security.refresh_ttl
        # JWT NumericDate has second precision. Persist that same instant so
        # the database family, signed token and browser cookie cannot drift.
        return datetime.fromtimestamp(int(expiry.timestamp()), timezone.utc)

    def _set_refresh_cookie(
        response: Response,
        token: str,
        expires_at: datetime,
    ) -> None:
        if browser_session is None:
            return
        absolute_expiry = _as_utc(expires_at)
        remaining_seconds = max(
            0,
            ceil((absolute_expiry - datetime.now(timezone.utc)).total_seconds()),
        )
        response.set_cookie(
            key=browser_session.cookie_name,
            value=token,
            max_age=remaining_seconds,
            expires=absolute_expiry,
            path=browser_session.cookie_path,
            secure=browser_session.secure,
            httponly=True,
            samesite=browser_session.same_site,
        )
        # Rotation can commit in the last fraction of the family lifetime.
        # The just-issued token may cross its NumericDate boundary before the
        # response cookie is assembled; signature/type claims remain safe to
        # use for the revocation-only companion hint.
        decoded = decode_token(cfg.security, token, verify_exp=False)
        if (
            not decoded
            or decoded.get("type") != "refresh"
            or not isinstance(decoded.get("sub"), str)
            or not isinstance(decoded.get("sid"), str)
        ):
            raise RuntimeError(
                "Cannot issue a family hint for an invalid refresh token"
            )
        family_expires_at = absolute_expiry + browser_session.family_cookie_grace
        family_hint = make_session_family_hint(
            cfg.security,
            decoded["sub"],
            decoded["sid"],
            expires_at=family_expires_at,
        )
        response.set_cookie(
            key=browser_session.family_cookie_name,
            value=family_hint,
            max_age=max(
                0,
                ceil((family_expires_at - datetime.now(timezone.utc)).total_seconds()),
            ),
            expires=family_expires_at,
            path=browser_session.cookie_path,
            secure=browser_session.secure,
            httponly=True,
            samesite=browser_session.same_site,
        )

    def _clear_refresh_cookie(
        response: Response,
        *,
        clear_family: bool = False,
    ) -> None:
        if browser_session is None:
            return
        response.delete_cookie(
            key=browser_session.cookie_name,
            path=browser_session.cookie_path,
            secure=browser_session.secure,
            httponly=True,
            samesite=browser_session.same_site,
        )
        if clear_family:
            response.delete_cookie(
                key=browser_session.family_cookie_name,
                path=browser_session.cookie_path,
                secure=browser_session.secure,
                httponly=True,
                samesite=browser_session.same_site,
            )

    def _set_private_response_headers(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"

    def _browser_refresh_rejection(detail: Any) -> HTTPException:
        response = Response()
        _set_private_response_headers(response)
        _clear_refresh_cookie(response)
        headers = {
            "Cache-Control": response.headers["cache-control"],
            "Pragma": response.headers["pragma"],
        }
        cookie_header = response.headers.get("set-cookie")
        if cookie_header is not None:
            headers["Set-Cookie"] = cookie_header
        return HTTPException(401, detail, headers=headers)

    def _issue_legacy_auth_response(
        user_id: EntityId,
    ) -> _TokenOut:
        return _tokens(user_id)

    def _issue_browser_auth_response(
        user_id: EntityId,
        refresh_token: str,
        refresh_expires_at: datetime,
        response: Response | None,
    ) -> _AccessTokenOut | _TokenOut:
        if response is None:
            raise RuntimeError("FastAPI did not provide a response object")
        _set_private_response_headers(response)
        _set_refresh_cookie(response, refresh_token, refresh_expires_at)
        access_token = make_access_token(cfg.security, user_id)
        if browser_session is not None and browser_session.allow_legacy_body_refresh:
            return _TokenOut(
                access_token=access_token,
                refresh_token=make_refresh_token(
                    cfg.security,
                    user_id,
                    expires_at=refresh_expires_at,
                ),
            )
        return _AccessTokenOut(access_token=access_token)

    def _jti_hash(token_id: str) -> str:
        return sha256(token_id.encode("utf-8")).hexdigest()

    async def _new_browser_session(
        user_id: EntityId,
        db: AsyncSession,
        *,
        expires_at: datetime | None = None,
    ) -> tuple[str, datetime]:
        if BrowserSession is None:
            raise RuntimeError("Browser session persistence is not configured")
        family_expires_at = _as_utc(expires_at or _new_family_expiry())
        if family_expires_at <= datetime.now(timezone.utc):
            raise HTTPException(401, "Invalid refresh token")
        token_id = secrets.token_urlsafe(32)
        session = BrowserSession(
            user_id=user_id,
            current_jti_hash=_jti_hash(token_id),
            expires_at=family_expires_at,
            revoked_at=None,
        )
        db.add(session)
        await db.flush()
        return (
            make_refresh_token(
                cfg.security,
                user_id,
                token_id=token_id,
                session_id=session.id,
                expires_at=family_expires_at,
            ),
            family_expires_at,
        )

    def _decode_refresh_claims(refresh_token: str) -> dict[str, Any]:
        if len(refresh_token) > REFRESH_TOKEN_MAX_LENGTH:
            raise HTTPException(401, "Invalid refresh token")
        decoded = decode_token(cfg.security, refresh_token)
        if not decoded or decoded.get("type") != "refresh":
            raise HTTPException(401, "Invalid refresh token")
        return decoded

    def _decode_browser_family_claims(token: str) -> dict[str, Any]:
        """Verify a signed family reference without requiring a live JWT exp.

        Logout is a revocation operation, not authentication. Accepting an
        expired, correctly signed stale generation closes the boundary where a
        refresh commits just before expiry and its Set-Cookie arrives after
        logout. The subsequent database update remains bounded by signed
        ``sid`` and ``sub``.
        """

        if len(token) > REFRESH_TOKEN_MAX_LENGTH:
            raise HTTPException(401, "Invalid refresh token")
        decoded = decode_token(cfg.security, token, verify_exp=False)
        if not decoded or decoded.get("type") not in {
            "refresh",
            "browser_session_family",
        }:
            raise HTTPException(401, "Invalid refresh token")
        return decoded

    def _refresh_claim_expiry(decoded: dict[str, Any]) -> datetime:
        raw_expiry = decoded.get("exp")
        if isinstance(raw_expiry, bool) or not isinstance(raw_expiry, int | float):
            raise HTTPException(401, "Invalid refresh token")
        try:
            return datetime.fromtimestamp(raw_expiry, timezone.utc)
        except OverflowError, OSError, ValueError:
            raise HTTPException(401, "Invalid refresh token")

    async def _user_from_refresh_claims(
        decoded: dict[str, Any],
        db: AsyncSession,
    ) -> Any:
        try:
            user_id = parse_user_id(decoded["sub"])
        except KeyError, InvalidEntityId, ValueError, TypeError:
            raise HTTPException(401, "Invalid refresh token")
        user = (await db.execute(select(U).where(U.id == user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        return user

    async def _rotate_browser_session(
        refresh_token: str,
        db: AsyncSession,
    ) -> tuple[Any, str, datetime]:
        if BrowserSession is None or parse_session_id is None:
            raise RuntimeError("Browser session persistence is not configured")
        decoded = _decode_refresh_claims(refresh_token)
        token_id = decoded.get("jti")
        raw_session_id = decoded.get("sid")
        if not isinstance(token_id, str) or not token_id:
            raise HTTPException(401, "Invalid refresh token")
        try:
            user_id = parse_user_id(decoded["sub"])
            session_id = parse_session_id(raw_session_id)
        except KeyError, InvalidEntityId, ValueError, TypeError:
            raise HTTPException(401, "Invalid refresh token")

        next_token_id = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        rotation_row = (
            await db.execute(
                update(BrowserSession)
                .where(
                    BrowserSession.id == session_id,
                    BrowserSession.user_id == user_id,
                    BrowserSession.current_jti_hash == _jti_hash(token_id),
                    BrowserSession.revoked_at.is_(None),
                    BrowserSession.expires_at > now,
                )
                .values(
                    current_jti_hash=_jti_hash(next_token_id),
                    updated_at=now,
                )
                .returning(
                    BrowserSession.user_id,
                    BrowserSession.expires_at,
                )
            )
        ).one_or_none()
        if rotation_row is None:
            # A validly signed stale generation is refresh-token reuse. The
            # failed CAS transaction must be ended before the revocation write,
            # otherwise rollback would discard the family kill-switch.
            await db.rollback()
            await db.execute(
                update(BrowserSession)
                .where(
                    BrowserSession.id == session_id,
                    BrowserSession.user_id == user_id,
                )
                .values(
                    revoked_at=func.coalesce(BrowserSession.revoked_at, now),
                    updated_at=now,
                )
            )
            await db.commit()
            raise HTTPException(401, "Invalid refresh token")
        rotated_user_id, raw_family_expiry = rotation_row
        family_expires_at = _as_utc(raw_family_expiry)

        user = (
            await db.execute(select(U).where(U.id == rotated_user_id))
        ).scalar_one_or_none()
        if user is None:
            await db.rollback()
            raise HTTPException(401, "User not found")
        await db.commit()
        next_refresh_token = make_refresh_token(
            cfg.security,
            user.id,
            token_id=next_token_id,
            session_id=session_id,
            expires_at=family_expires_at,
        )
        return user, next_refresh_token, family_expires_at

    async def _migrate_legacy_refresh(
        refresh_token: str,
        db: AsyncSession,
    ) -> tuple[Any, str, datetime]:
        decoded = _decode_refresh_claims(refresh_token)
        if decoded.get("jti") is not None or decoded.get("sid") is not None:
            raise HTTPException(401, "Invalid refresh token")
        user = await _user_from_refresh_claims(decoded, db)
        next_refresh_token, family_expires_at = await _new_browser_session(
            user.id,
            db,
            expires_at=_refresh_claim_expiry(decoded),
        )
        await db.commit()
        return user, next_refresh_token, family_expires_at

    async def _revoke_browser_session(
        refresh_token: str,
        db: AsyncSession,
    ) -> None:
        """Revoke the signed family even when the presented JWT is stale.

        Matching only the current JTI would let a refresh that committed just
        before logout but delivered its Set-Cookie later resurrect the family.
        The family ID and user ID are signed, so revoking by both is safe and
        makes logout final for every in-flight generation of that family.
        """

        if BrowserSession is None or parse_session_id is None:
            return
        try:
            decoded = _decode_browser_family_claims(refresh_token)
            user_id = parse_user_id(decoded["sub"])
            session_id = parse_session_id(decoded["sid"])
        except (
            HTTPException,
            KeyError,
            InvalidEntityId,
            ValueError,
            TypeError,
        ):
            return
        await db.execute(
            update(BrowserSession)
            .where(
                BrowserSession.id == session_id,
                BrowserSession.user_id == user_id,
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=func.now(), updated_at=func.now())
        )
        await db.commit()

    async def _revoke_all_browser_sessions(
        user_id: EntityId,
        db: AsyncSession,
    ) -> None:
        if BrowserSession is None:
            return
        now = datetime.now(timezone.utc)
        await db.execute(
            update(BrowserSession)
            .where(
                BrowserSession.user_id == user_id,
                BrowserSession.revoked_at.is_(None),
            )
            .values(revoked_at=now, updated_at=now)
        )
        await db.commit()

    async def register(
        payload,
        request: Request,
        response: Response = None,
        db: AsyncSession = Depends(cfg.get_db),
    ):
        _validate_browser_request(request)
        if registration_limiter is not None:
            registration_limiter.check(request)
        username = _normalize_username(payload.username, require_path_safe=True)
        invite = None
        invite_conditions = None
        if Invite is not None:
            invite_conditions = [
                Invite.code == payload.invite_code,
                Invite.used_at.is_(None),
            ]
            if hasattr(Invite, "revoked_at"):
                invite_conditions.append(Invite.revoked_at.is_(None))
            if hasattr(Invite, "expires_at"):
                invite_conditions.append(
                    or_(Invite.expires_at.is_(None), Invite.expires_at > func.now())
                )

            # Reject random or unavailable codes before doing an expensive
            # bcrypt hash. Roll the read transaction back even for a valid
            # code so the later claim remains write-first on SQLite.
            invite_available = (
                await db.execute(select(Invite.code).where(*invite_conditions).limit(1))
            ).scalar_one_or_none()
            await db.rollback()
            if invite_available is None:
                raise HTTPException(400, "Invalid or unavailable invite code")

        # Hash outside the invite claim transaction. A racing registration can
        # still win after the cheap precheck; the atomic UPDATE below remains
        # the authority and admits exactly one claimant.
        password_hash = await password_work_limiter.run(
            hash_password,
            payload.password,
        )

        if Invite is not None:
            invite = (
                await db.execute(
                    update(Invite)
                    .where(*invite_conditions)
                    .values(used_at=func.now())
                    .returning(Invite)
                )
            ).scalar_one_or_none()
            if invite is None:
                await db.rollback()
                raise HTTPException(400, "Invalid or unavailable invite code")

        normalized_user = func.lower(func.trim(U.username))
        existing = (
            await db.execute(select(U).where(normalized_user == username).limit(1))
        ).scalar_one_or_none()
        if existing:
            await db.rollback()
            raise HTTPException(400, "Username already taken")

        user_kwargs: dict[str, Any] = {
            "username": username,
            "password_hash": password_hash,
        }
        for fname in cfg.extra_register_fields:
            v = getattr(payload, fname, None)
            if v is not None:
                user_kwargs[fname] = v
        user = U(**user_kwargs)
        browser_refresh_token: str | None = None
        browser_refresh_expires_at: datetime | None = None
        try:
            db.add(user)
            await db.flush()

            if cfg.after_register_fn is not None:
                await cfg.after_register_fn(user, db)

            if invite is not None:
                invite.used_by_user_id = user.id
            if browser_session is not None:
                (
                    browser_refresh_token,
                    browser_refresh_expires_at,
                ) = await _new_browser_session(user.id, db)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if is_unique_violation(exc):
                raise HTTPException(
                    409,
                    "Username or email already registered",
                ) from exc
            raise
        await db.refresh(user)
        if browser_session is None:
            return _issue_legacy_auth_response(user.id)
        if browser_refresh_token is None or browser_refresh_expires_at is None:
            raise RuntimeError("Browser refresh token was not prepared")
        return _issue_browser_auth_response(
            user.id,
            browser_refresh_token,
            browser_refresh_expires_at,
            response,
        )

    @router.post(
        "/login",
        response_model=(
            _TokenOut
            if browser_session is None or browser_session.allow_legacy_body_refresh
            else _AccessTokenOut
        ),
    )
    async def login(
        payload: _LoginIn,
        request: Request,
        response: Response = None,
        db: AsyncSession = Depends(cfg.get_db),
    ):
        _validate_browser_request(request)
        if login_limiter is not None:
            login_limiter.check(request)
        username = _normalize_username(payload.username)
        users = (
            (
                await db.execute(
                    select(U)
                    .where(func.lower(func.trim(U.username)) == username)
                    .limit(2)
                )
            )
            .scalars()
            .all()
        )
        credentials = (users[0].id, users[0].password_hash) if len(users) == 1 else None
        # SQLAlchemy autobegins a read transaction for the lookup. Copy the
        # immutable credentials and release the connection before bcrypt so a
        # login burst cannot occupy the application pool with CPU-bound work.
        await db.rollback()
        password_valid = credentials is not None and await password_work_limiter.run(
            verify_password,
            payload.password,
            credentials[1],
        )
        if not password_valid or credentials is None:
            raise HTTPException(401, "Invalid credentials")
        user_id = credentials[0]
        if browser_session is None:
            return _issue_legacy_auth_response(user_id)
        (
            browser_refresh_token,
            browser_refresh_expires_at,
        ) = await _new_browser_session(user_id, db)
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return _issue_browser_auth_response(
            user_id,
            browser_refresh_token,
            browser_refresh_expires_at,
            response,
        )

    async def _refresh_user(refresh_token: str, db: AsyncSession) -> Any:
        return await _user_from_refresh_claims(
            _decode_refresh_claims(refresh_token),
            db,
        )

    if browser_session is None:

        @router.post("/refresh", response_model=_TokenOut)
        async def refresh(
            payload: _RefreshIn,
            request: Request,
            db: AsyncSession = Depends(cfg.get_db),
        ):
            if refresh_limiter is not None:
                refresh_limiter.check(request)
            user = await _refresh_user(payload.refresh_token, db)
            return _tokens(user.id)

    else:
        if refresh_cookie_scheme is None:
            raise RuntimeError("Browser refresh cookie scheme was not configured")

        async def _refresh_browser_session(
            request: Request,
            response: Response,
            refresh_cookie: str | None,
            payload: _RefreshIn | None,
            db: AsyncSession,
        ) -> _AccessTokenOut | _TokenOut:
            _validate_browser_request(request)
            if refresh_limiter is not None:
                refresh_limiter.check(request)
            try:
                if refresh_cookie:
                    (
                        user,
                        next_refresh_token,
                        family_expires_at,
                    ) = await _rotate_browser_session(
                        refresh_cookie,
                        db,
                    )
                elif payload is not None and browser_session.allow_legacy_body_refresh:
                    (
                        user,
                        next_refresh_token,
                        family_expires_at,
                    ) = await _migrate_legacy_refresh(
                        payload.refresh_token,
                        db,
                    )
                else:
                    raise HTTPException(401, "Missing refresh token")
            except HTTPException as exc:
                if exc.status_code == 401:
                    raise _browser_refresh_rejection(exc.detail) from exc
                raise
            return _issue_browser_auth_response(
                user.id,
                next_refresh_token,
                family_expires_at,
                response,
            )

        if browser_session.allow_legacy_body_refresh:

            @router.post("/refresh", response_model=_TokenOut)
            async def refresh_browser_session_transition(
                request: Request,
                response: Response,
                payload: _RefreshIn | None = None,
                refresh_cookie: str | None = Security(refresh_cookie_scheme),
                db: AsyncSession = Depends(cfg.get_db),
            ) -> _TokenOut:
                return await _refresh_browser_session(
                    request,
                    response,
                    refresh_cookie,
                    payload,
                    db,
                )

        else:

            @router.post("/refresh", response_model=_AccessTokenOut)
            async def refresh_browser_session(
                request: Request,
                response: Response,
                refresh_cookie: str | None = Security(refresh_cookie_scheme),
                db: AsyncSession = Depends(cfg.get_db),
            ) -> _AccessTokenOut:
                return await _refresh_browser_session(
                    request,
                    response,
                    refresh_cookie,
                    None,
                    db,
                )

        @router.post("/logout", response_model=_LogoutOut)
        async def logout_browser_session(
            request: Request,
            response: Response,
            refresh_cookie: str | None = Security(refresh_cookie_scheme),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> _LogoutOut:
            _validate_browser_request(request)
            family_hint = request.cookies.get(browser_session.family_cookie_name)
            family_references = dict.fromkeys(
                reference for reference in (refresh_cookie, family_hint) if reference
            )
            for family_reference in family_references:
                await _revoke_browser_session(family_reference, db)
            _set_private_response_headers(response)
            _clear_refresh_cookie(response, clear_family=True)
            return _LogoutOut(ok=True)

        @router.post("/revoke-all", response_model=_LogoutOut)
        async def revoke_all_browser_sessions(
            request: Request,
            response: Response,
            user: Any = Depends(cfg.get_current_user),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> _LogoutOut:
            _validate_browser_request(request)
            await _revoke_all_browser_sessions(user.id, db)
            _set_private_response_headers(response)
            _clear_refresh_cookie(response, clear_family=True)
            return _LogoutOut(ok=True)

    @router.get("/me", response_model=cfg.me_response_model)
    async def me(
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        result = dict(cfg.user_out_fn(user))
        if cfg.me_extra_fn is not None:
            result.update(await cfg.me_extra_fn(user, db))
        return result

    async def update_me(
        payload,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        cfg.apply_update_fn(user, payload)
        db.add(user)
        await commit_or_409(
            db,
            detail="Username or email already registered",
        )
        await db.refresh(user)
        result = dict(cfg.user_out_fn(user))
        if cfg.me_extra_fn is not None:
            result.update(await cfg.me_extra_fn(user, db))
        return result

    # Patch annotations so FastAPI sees the dynamic Pydantic schemas as a
    # request body. With `from __future__ import annotations`, a name like
    # `payload: RegisterIn` would be stored as the string "RegisterIn" and
    # FastAPI's get_type_hints resolves it against module globals — where
    # the closure-local class doesn't exist — falling back to a query param.
    register.__annotations__["payload"] = RegisterIn
    update_me.__annotations__["payload"] = cfg.update_me_schema
    router.add_api_route(
        "/register",
        register,
        methods=["POST"],
        response_model=(
            _TokenOut
            if browser_session is None or browser_session.allow_legacy_body_refresh
            else _AccessTokenOut
        ),
    )
    router.add_api_route(
        "/me",
        update_me,
        methods=["PATCH"],
        response_model=cfg.me_response_model,
    )

    return router
