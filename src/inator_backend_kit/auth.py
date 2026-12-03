"""Plug-and-play /auth router factory.

A project provides its User + InviteCode models plus tiny adapter
functions for the user→dict serialization and the partial-update
payload, and gets back a fully-wired APIRouter with:

  POST /auth/register    — username + password + invite_code → tokens
  POST /auth/login       — username + password               → tokens
  POST /auth/refresh     — refresh_token → tokens (stateless, deprecated)
  GET  /auth/me          — current user
  PATCH /auth/me         — update mutable fields
  POST /auth/password    — current + new password (browser sessions only)
  GET  /auth/sessions    — the account's live browser sessions (browser sessions only)
  DELETE /auth/sessions/{id}         — sign one of them out
  POST /auth/sessions/revoke-others  — sign out all but the calling one

Invites can be disabled by passing `invite_model=None` (open signup).
Callers must explicitly choose either the legacy JSON bearer-refresh contract
or a `BrowserSessionConfig` with an HttpOnly refresh cookie plus memory-only
access-token contract.
"""

from __future__ import annotations

import asyncio
import logging
import warnings
from collections import deque
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from math import ceil
from threading import Lock
from time import monotonic
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, Security
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import cookie_parser
from pydantic import BaseModel
from sqlalchemy import func, or_, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .security import (
    PasswordWorkLimiter,
    SecurityConfig,
    hash_password,
    verify_password,
    verify_password_for_unknown_user,
    make_access_token,
    make_refresh_token,
    decode_token,
)
from .api_models import (
    AuthAccessTokenOut,
    AuthTokensOut,
    BrowserSessionOut,
    BrowserSessionsRevokedOut,
    OperationOkOut,
)
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .deps import _require_browser_session_binding
from .preferences import (
    PREFERENCES_MODEL_ATTRIBUTE,
    SQLPreferences,
    header_time_zone,
    signup_locale,
)
from .ids import EntityId, EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .database_errors import is_unique_violation
from .persistence import commit_or_409
from .request_auth import get_request_auth_context
from ._account_state import (
    ACCOUNT_DISABLED,
    hash_reset_code,
    delete_user_push_subscriptions,
    is_account_disabled,
    revoke_user_sessions,
)
from .bootstrap import Bootstrap, has_users
from .invite_codes import (
    DEFAULT_INVITE_CODE_PREFIX,
    validated_invite_code_prefix,
)
from .invites import _invite_code_condition
from .kit_settings import (
    InstanceSettings,
    read_instance_settings,
    stage_bootstrap_claim,
)
from .password_login import (
    PASSWORD_LOGIN_DISABLED,
    PasswordLoginPolicy,
)
from .rate_limit import (
    ClientKeyResolver,
    SlidingWindowRateLimiter,
    request_client_host,
)
from ._auth_browser import (
    BrowserSessionConfig,
    browser_session_config_from_env as browser_session_config_from_env,
    cleanup_browser_sessions,
)
from ._auth_session_runtime import _BrowserAuthRuntime, session_client
from ._auth_session_values import PASSWORD_SIGN_IN, SIGN_IN_SSO
from ._auth_models import (
    AUTH_PROFILE_FIELD_MAX_LENGTHS as AUTH_PROFILE_FIELD_MAX_LENGTHS,
    BCRYPT_PASSWORD_MAX_BYTES as BCRYPT_PASSWORD_MAX_BYTES,
    INVITE_CODE_MAX_LENGTH as INVITE_CODE_MAX_LENGTH,
    PASSWORD_MIN_LENGTH as PASSWORD_MIN_LENGTH,
    REFRESH_TOKEN_MAX_LENGTH as REFRESH_TOKEN_MAX_LENGTH,
    USERNAME_MAX_LENGTH as USERNAME_MAX_LENGTH,
    USERNAME_MIN_LENGTH as USERNAME_MIN_LENGTH,
    USERNAME_PATTERN as USERNAME_PATTERN,
    _build_register_schema,
    _LoginIn,
    _LogoutOut,
    _meets_password_policy,
    _normalize_username,
    _registration_username,
    _PasswordChangeIn,
    _PasswordResetIn,
    _RefreshIn,
    RegistrationOut,
)


REGISTRATION_RATE_LIMIT_WINDOW_SECONDS = 60.0
# Failed invite redemptions accepted from all clients together in one window:
# 25 per 15 minutes is 100 an hour, and a spent budget clears within minutes.
DEFAULT_INVITE_FAILURE_LIMIT = 25
DEFAULT_INVITE_FAILURE_WINDOW_SECONDS = 900.0
INVITE_FAILURES_EXHAUSTED = "Too many invalid invite codes. Try again later."
# Stable ``detail.code`` values of ``POST /auth/password`` refusals.
CURRENT_PASSWORD_INVALID = "current_password_invalid"
PASSWORD_POLICY_VIOLATION = "password_policy_violation"
PASSWORD_CHANGE_RATE_LIMITED = "password_change_rate_limited"
PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION = "password_change_requires_browser_session"
API_TOKEN_REVOCATION_UNAVAILABLE = "api_token_revocation_unavailable"
# Stable ``detail.code`` values of the ``/auth/sessions`` refusals.
SESSIONS_REQUIRE_BROWSER_SESSION = "sessions_require_browser_session"
SESSION_NOT_FOUND = "session_not_found"
# Stable ``detail.code`` values of ``POST /auth/register`` and
# ``POST /auth/login`` refusals; ``detail.message`` keeps the old text.
USERNAME_TAKEN = "username_taken"
USERNAME_OR_EMAIL_TAKEN = "username_or_email_taken"
USERNAME_INVALID = "username_invalid"
INVITE_CODE_INVALID = "invite_code_invalid"
INVITE_FAILURES_EXHAUSTED_CODE = "invite_failures_exhausted"
BOOTSTRAP_CODE_INVALID = "bootstrap_code_invalid"
BOOTSTRAP_ALREADY_CLAIMED = "bootstrap_already_claimed"
REGISTRATION_CLOSED = "registration_closed"
PASSWORD_RESET_INVALID = "password_reset_invalid"
REGISTRATION_RATE_LIMITED = "registration_rate_limited"
INVALID_CREDENTIALS = "invalid_credentials"
LOGIN_RATE_LIMITED = "login_rate_limited"
# ``POST /auth/refresh`` in browser mode: the Cookie header carries the
# refresh cookie's name more than once (another host of the parent domain set
# one). The answer clears nothing, so every later refresh is refused too.
REFRESH_COOKIE_AMBIGUOUS = "refresh_cookie_ambiguous"


def _coded_http_error(
    status_code: int,
    code: str,
    message: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    """An HTTPException with the kit's canonical ``{code, message, params}``."""

    detail: dict[str, Any] = {"code": code, "message": message}
    if params:
        detail["params"] = params
    return HTTPException(status_code, detail, headers=headers)


def _password_policy_violation(subject: str) -> HTTPException:
    return _coded_http_error(
        422,
        PASSWORD_POLICY_VIOLATION,
        f"{subject} must be at least {PASSWORD_MIN_LENGTH} "
        f"characters and at most {BCRYPT_PASSWORD_MAX_BYTES} UTF-8 bytes",
        params={
            "min_length": PASSWORD_MIN_LENGTH,
            "max_bytes": BCRYPT_PASSWORD_MAX_BYTES,
        },
    )


def _invite_code_invalid() -> HTTPException:
    return _coded_http_error(
        400, INVITE_CODE_INVALID, "Invalid or unavailable invite code"
    )


def _password_login_disabled() -> HTTPException:
    return _coded_http_error(
        403,
        PASSWORD_LOGIN_DISABLED,
        "Password sign-in is switched off; use single sign-on",
    )


def _invalid_credentials() -> HTTPException:
    # One code for an unknown user and a wrong password: no username oracle.
    return _coded_http_error(401, INVALID_CREDENTIALS, "Invalid credentials")


def _check_limit(
    limiter: SlidingWindowRateLimiter,
    request: Request,
    code: str,
    message: str,
) -> None:
    """Spend one attempt; a spent budget answers 429 with ``code``."""

    try:
        limiter.check(request)
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        raise _coded_http_error(429, code, message, headers=exc.headers) from exc


# What the routes below answer when they refuse a request themselves;
# create_auth_router declares, per route, the ones its configuration allows.
_RETRY_AFTER = {"Retry-After": "Seconds until the next attempt can be accepted"}
_ORIGIN_REFUSED = DependencyErrorResponse(
    403,
    "The Origin header is missing or names an origin the server does not allow",
)
_LOGIN_REFUSED = DependencyErrorResponse(
    401, "The username or password is wrong", codes=(INVALID_CREDENTIALS,)
)
_LOGIN_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many sign-in attempts from this client; retry after the Retry-After delay",
    codes=(LOGIN_RATE_LIMITED,),
    headers=_RETRY_AFTER,
)
# PATCH /auth/me spends the sign-in budget but answers without a code.
_PROFILE_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many sign-in attempts from this client; retry after the Retry-After delay",
    headers=_RETRY_AFTER,
)
_REGISTRATION_REFUSED = DependencyErrorResponse(
    400,
    "The invite code is invalid or no longer available, or the username is taken",
    codes=(INVITE_CODE_INVALID, USERNAME_TAKEN),
)
_REGISTRATION_INVALID = DependencyErrorResponse(
    422,
    "The username or the password does not meet the registration policy",
    codes=(USERNAME_INVALID, PASSWORD_POLICY_VIOLATION),
)
_REGISTRATION_CONFLICT = DependencyErrorResponse(
    409,
    "The username or email was registered by a concurrent request",
    codes=(USERNAME_OR_EMAIL_TAKEN,),
)
_BOOTSTRAP_CODE_REFUSED = DependencyErrorResponse(
    400,
    "No account exists yet and the bootstrap code is wrong or missing",
    codes=(BOOTSTRAP_CODE_INVALID,),
)
_BOOTSTRAP_CLAIMED = DependencyErrorResponse(
    409,
    "A concurrent first registration set the instance up",
    codes=(BOOTSTRAP_ALREADY_CLAIMED,),
)
_REGISTRATION_CLOSED = DependencyErrorResponse(
    403, "Registration is closed on this instance", codes=(REGISTRATION_CLOSED,)
)
_ACCOUNT_DISABLED = DependencyErrorResponse(
    403, "The account is disabled", codes=(ACCOUNT_DISABLED,)
)
_PASSWORD_RESET_REFUSED = DependencyErrorResponse(
    400,
    "The reset code is wrong, used or expired",
    codes=(PASSWORD_RESET_INVALID,),
)
_REGISTRATION_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many registration attempts from this client; "
    "retry after the Retry-After delay",
    codes=(REGISTRATION_RATE_LIMITED,),
    headers=_RETRY_AFTER,
)
_INVITE_FAILURES_EXHAUSTED = DependencyErrorResponse(
    429,
    "Too many invalid invite codes from all clients; "
    "retry after the Retry-After delay",
    codes=(INVITE_FAILURES_EXHAUSTED_CODE,),
    headers=_RETRY_AFTER,
)
_REFRESH_REFUSED = DependencyErrorResponse(
    401, "The refresh token is missing, invalid, expired or already used"
)
_BROWSER_REFRESH_REFUSED = DependencyErrorResponse(
    _REFRESH_REFUSED.status_code,
    _REFRESH_REFUSED.description,
    headers={"Set-Cookie": "Clears the refresh cookie"},
)
_REFRESH_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many refresh attempts from this client; retry after the Retry-After delay",
    headers=_RETRY_AFTER,
)
_PASSWORD_CHANGE_NEEDS_BROWSER_SESSION = DependencyErrorResponse(
    403,
    "Only a signed-in browser session can change the password",
    codes=(PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION,),
)
_PASSWORD_CHANGE_RATE_LIMITED = DependencyErrorResponse(
    429,
    "Too many password attempts from this client; retry after the Retry-After delay",
    codes=(PASSWORD_CHANGE_RATE_LIMITED,),
    headers=_RETRY_AFTER,
)
_CURRENT_PASSWORD_REFUSED = DependencyErrorResponse(
    400, "The current password is incorrect", codes=(CURRENT_PASSWORD_INVALID,)
)
_NEW_PASSWORD_REFUSED = DependencyErrorResponse(
    422,
    "The new password does not meet the registration policy",
    codes=(PASSWORD_POLICY_VIOLATION,),
)
_API_TOKEN_REVOCATION_REFUSED = DependencyErrorResponse(
    422,
    "The server cannot revoke API tokens with a password change",
    codes=(API_TOKEN_REVOCATION_UNAVAILABLE,),
)
_SESSIONS_NEED_BROWSER_SESSION = DependencyErrorResponse(
    403,
    "Only a signed-in browser session can see or end sessions",
    codes=(SESSIONS_REQUIRE_BROWSER_SESSION,),
)
_SESSION_NOT_FOUND = DependencyErrorResponse(
    404,
    "The signed-in account has no live session by that id",
    codes=(SESSION_NOT_FOUND,),
)
_SESSION_ENDED_MEANWHILE = DependencyErrorResponse(
    401, "The browser session expired or was revoked during the request"
)
_PROFILE_CONFLICT = DependencyErrorResponse(
    409, "The username or email is already registered"
)
logger = logging.getLogger(__name__)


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
    login_limiter:     optional prebuilt login limiter, shared with other
                       routes that check the password (``create_auth_bundle``
                       passes it to the tokens router). When set,
                       ``login_rate_limit_per_minute`` is not read.
    invite_failure_limit:
                       failed invite redemptions accepted from all clients
                       together within ``invite_failure_window_seconds``.
                       Once spent, every registration with an invite answers
                       429 with ``Retry-After`` before its code is looked up,
                       valid codes included, until the oldest failure leaves
                       the window. The per-client register limit cannot stop
                       a guesser with many addresses; this can. An attacker
                       can also spend it on purpose and hold sign-ups off,
                       so keep the window short: the default is 25 in 15
                       minutes. Set to `None` or `0` to disable. Counted per
                       process, like the other limits.
    invite_failure_window_seconds:
                       the window of ``invite_failure_limit``.
    token_model:       the application's API-token model, needed by the two
                       options below; its rows must carry ``user_id``.
    token_revoked_on_password_change:
                       ``POST /auth/password`` and ``POST
                       /auth/password-reset`` also delete every API token
                       of the user, in the transaction that stores the new
                       hash. Off by default: API tokens survive a password
                       change unless the request sends
                       ``"revoke_api_tokens": true`` (the user's choice; needs
                       ``token_model``). Needs ``browser_session`` and
                       ``token_model``.
    token_revoked_on_revoke_all:
                       ``POST /auth/revoke-all`` also deletes every API token
                       of the user, in the transaction that revokes the
                       sessions. Off by default. Needs ``browser_session``
                       and ``token_model``.
    invite_code_prefix:
                       the application's short name that starts its invite
                       codes (``THING-XXXX-XXXX-XXXX``); typed codes may omit
                       it. ``"WI"`` by default.
    setting_model:     the application's ``KitSettingMixin`` model. With it
                       ``registration.mode`` applies (invite, open, closed;
                       see ``kit_settings``) and ``GET /auth/registration``
                       says which is in force.
    bootstrap:         ``bootstrap_from_env()``: while no user exists,
                       registration takes ``BOOTSTRAP_CODE`` instead of an
                       invite and makes the admin. Needs ``setting_model``.
    push_subscription_model:
                       the application's push-subscription model (rows with
                       ``user_id``). ``POST /auth/revoke-all`` and ``POST
                       /auth/password-reset`` end every session, and with it
                       forget every Web Push subscription of the user in the
                       same transaction: a signed-out device is sent nothing.
                       ``POST /auth/password`` keeps them (it keeps the
                       calling session, and nothing tells which subscription
                       is that browser's).
    password_login_policy:
                       a ``PasswordLoginPolicy`` (``password_login``): with it
                       ``/auth/login`` and ``/auth/register`` answer 403
                       ``password_login_disabled`` where ``PASSWORD_LOGIN=off``
                       switched password sign-in off for the instance (and
                       its lockout guard let it). An account without a
                       password (made by single sign-on, or whose owner
                       removed it) costs a dummy bcrypt like an unknown
                       username.
    preferences_model: the application's ``preferences`` model. A new
                       account (``/auth/register``, an SSO first sign-in)
                       gets the locale its sign-up named (the body's
                       ``locale``, else ``Accept-Language``) as
                       ``detected_locale`` and, on ``/auth/register``, the
                       ``X-Timezone`` zone as ``detected_time_zone``, in the
                       registration's transaction, so its dates are right
                       before its browser's first report. ``None``: the model
                       ``me_extra_fn`` reads when it is
                       ``preferences_me_extra``'s, else off.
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
    login_limiter: SlidingWindowRateLimiter | None = None
    invite_failure_limit: int | None = DEFAULT_INVITE_FAILURE_LIMIT
    invite_failure_window_seconds: float = DEFAULT_INVITE_FAILURE_WINDOW_SECONDS
    token_model: type | None = None
    token_revoked_on_password_change: bool = False
    token_revoked_on_revoke_all: bool = False
    invite_code_prefix: str = DEFAULT_INVITE_CODE_PREFIX
    setting_model: type | None = None
    bootstrap: Bootstrap | None = None
    push_subscription_model: type | None = None
    password_login_policy: PasswordLoginPolicy | None = None
    provider_logout: Any = None
    preferences_model: type | None = None

    @property
    def account_preferences_model(self) -> type | None:
        """The preferences table a new account's locale goes to:
        ``preferences_model``, else the one ``me_extra_fn`` reads when it is
        ``preferences_me_extra``'s."""

        if self.preferences_model is not None:
            return self.preferences_model
        return getattr(self.me_extra_fn, PREFERENCES_MODEL_ATTRIBUTE, None)


_AccessTokenOut = AuthAccessTokenOut
_TokenOut = AuthTokensOut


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


class _InviteFailureBudget:
    """Failed invite redemptions of all clients in one sliding window."""

    def __init__(self, *, limit: int, window_seconds: float) -> None:
        self._limit = limit
        self._window_seconds = window_seconds
        self._failures: deque[float] = deque()
        self._lock = Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_seconds
        while self._failures and self._failures[0] <= cutoff:
            self._failures.popleft()

    def check(self) -> None:
        """Raise 429 with ``Retry-After`` while the budget is spent."""

        now = monotonic()
        with self._lock:
            self._prune(now)
            if len(self._failures) < self._limit:
                return
            retry_after = max(
                1,
                ceil(
                    self._failures[-self._limit] + self._window_seconds - now
                ),
            )
        raise _coded_http_error(
            429,
            INVITE_FAILURES_EXHAUSTED_CODE,
            INVITE_FAILURES_EXHAUSTED,
            headers={"Retry-After": str(retry_after)},
        )

    def record_failure(self) -> None:
        now = monotonic()
        with self._lock:
            self._prune(now)
            self._failures.append(now)


def _cookie_values(request: Request, name: str) -> list[str]:
    """Every value of the cookies called ``name`` in the raw ``Cookie`` header(s).

    ``request.cookies`` keeps one value per name (the last), so a second
    cookie of the same name (set by a sibling host for the parent domain) is
    invisible there. Each pair is parsed by Starlette's own cookie parser.
    """
    values: list[str] = []
    for header in request.headers.getlist("cookie"):
        for chunk in header.split(";"):
            parsed = cookie_parser(chunk)
            if name in parsed:
                values.append(parsed[name])
    return values


def create_auth_router(cfg: AuthConfig, *, prefix: str = "/auth") -> APIRouter:
    if cfg.browser_session is None:
        warnings.warn(
            "create_auth_router without browser_session (the stateless "
            "POST /auth/refresh that takes a refresh token in the body) is "
            "deprecated since 0.25.0 and will be removed in 3.0: its refresh tokens are "
            "neither rotated nor revocable. Pass a BrowserSessionConfig.",
            DeprecationWarning,
            stacklevel=2,
        )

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
    login_limiter = cfg.login_limiter or build_limiter(
        cfg.login_rate_limit_per_minute,
        config_name="login_rate_limit_per_minute",
        detail="Too many login attempts",
    )
    refresh_limiter = build_limiter(
        cfg.refresh_rate_limit_per_minute,
        config_name="refresh_rate_limit_per_minute",
        detail="Too many refresh attempts",
    )
    invite_failure_limit = cfg.invite_failure_limit
    if invite_failure_limit is not None and (
        isinstance(invite_failure_limit, bool)
        or not isinstance(invite_failure_limit, int)
        or invite_failure_limit < 0
    ):
        raise ValueError(
            f"invite_failure_limit={invite_failure_limit!r} must be a "
            "non-negative integer or None"
        )
    if not cfg.invite_failure_window_seconds > 0:
        raise ValueError("invite_failure_window_seconds must be positive")
    invite_failures = (
        _InviteFailureBudget(
            limit=invite_failure_limit,
            window_seconds=cfg.invite_failure_window_seconds,
        )
        if invite_failure_limit and cfg.invite_model is not None
        else None
    )
    invite_prefix = validated_invite_code_prefix(cfg.invite_code_prefix)
    Setting = cfg.setting_model
    bootstrap = cfg.bootstrap
    if bootstrap is not None and Setting is None:
        raise ValueError(
            "bootstrap needs setting_model: the first registration claims the "
            "instance with a row there, so two at once make one admin"
        )
    RegisterIn = _build_register_schema(
        cfg.extra_register_fields,
        invite_required=(
            cfg.invite_model is not None and Setting is None and bootstrap is None
        ),
        invite_optional=Setting is not None or bootstrap is not None,
    )
    U = cfg.user_model
    Invite = cfg.invite_model
    preferences_model = cfg.account_preferences_model
    resettable = hasattr(U, "password_reset_hash")
    default_mode = "invite" if Invite is not None else "open"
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
    _require_browser_session_binding(
        cfg.get_current_user,
        BrowserSession,
        owner="AuthConfig.get_current_user",
        remedy=(
            "build it with make_get_current_user(..., "
            "browser_session_model=BrowserSessionConfig.session_model)"
        ),
    )

    revoked_token_options = [
        name
        for name in ("token_revoked_on_password_change", "token_revoked_on_revoke_all")
        if getattr(cfg, name)
    ]
    if revoked_token_options:
        options = " and ".join(revoked_token_options)
        if browser_session is None:
            raise ValueError(
                f"{options} needs browser_session: the legacy token contract "
                "has no password change or revoke-all route"
            )
        if cfg.token_model is None or not hasattr(cfg.token_model, "user_id"):
            raise ValueError(
                f"{options} needs token_model, an API-token model with user_id"
            )

    password_work_limiter = cfg.password_work_limiter
    if not isinstance(password_work_limiter, PasswordWorkLimiter):
        raise TypeError("password_work_limiter must be a PasswordWorkLimiter")

    browser_runtime = (
        _BrowserAuthRuntime(
            config=browser_session,
            security=cfg.security,
            session_model=BrowserSession,
            user_model=U,
            parse_user_id=parse_user_id,
            parse_session_id=parse_session_id,
            get_db=cfg.get_db,
            # Resolve this public compatibility seam at router construction so
            # application tests can continue monkeypatching ``auth``.
            cleanup_sessions=cleanup_browser_sessions,
            refresh_token_max_length=REFRESH_TOKEN_MAX_LENGTH,
            token_model=cfg.token_model,
            revoke_tokens_on_password_change=cfg.token_revoked_on_password_change,
            revoke_tokens_on_revoke_all=cfg.token_revoked_on_revoke_all,
            push_subscription_model=cfg.push_subscription_model,
        )
        if browser_session is not None
        and BrowserSession is not None
        and parse_session_id is not None
        else None
    )

    async def _cleanup_browser_session_batch() -> None:
        if browser_runtime is None:
            return
        await browser_runtime.cleanup_batch()

    def _cancelling() -> bool:
        task = asyncio.current_task()
        return task is not None and task.cancelling() > 0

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
                if not _cancelling():
                    logger.exception("Browser-session cleanup failed")
            # A shutdown's cancel that the batch's database work turned into
            # its own error (a rollback cut short) or swallowed: stop, as the
            # cancel asked, whatever the batch answered.
            if _cancelling():
                raise asyncio.CancelledError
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

    def _validate_browser_request(request: Request) -> None:
        if browser_runtime is not None:
            browser_runtime.validate_request(request)

    def _issue_legacy_auth_response(
        user_id: EntityId,
    ) -> _TokenOut:
        return _tokens(user_id)

    def _issue_browser_auth_response(
        user_id: EntityId,
        refresh_token: str,
        refresh_expires_at: datetime,
        response: Response | None,
    ) -> _AccessTokenOut:
        if browser_runtime is None:
            raise RuntimeError("Browser session persistence is not configured")
        return browser_runtime.issue_auth_response(
            user_id,
            refresh_token,
            refresh_expires_at,
            response,
        )

    async def _new_browser_session(
        user_id: EntityId,
        db: AsyncSession,
        request: Request,
    ) -> tuple[str, datetime]:
        if browser_runtime is None:
            raise RuntimeError("Browser session persistence is not configured")
        # Registration and login both sign in with a password; single
        # sign-on starts its sessions in the oidc feature.
        return await browser_runtime.new_session(
            user_id, db, client=session_client(request), sign_in=PASSWORD_SIGN_IN
        )

    def _decode_refresh_claims(refresh_token: str) -> dict[str, Any]:
        if len(refresh_token) > REFRESH_TOKEN_MAX_LENGTH:
            raise HTTPException(401, "Invalid refresh token")
        decoded = decode_token(cfg.security, refresh_token)
        if not decoded or decoded.get("type") != "refresh":
            raise HTTPException(401, "Invalid refresh token")
        return decoded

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
        if is_account_disabled(user):
            raise HTTPException(401, "Account disabled")
        return user

    async def _rotate_browser_session(
        refresh_token: str,
        db: AsyncSession,
        request: Request,
    ) -> tuple[Any, str, datetime]:
        if browser_runtime is None:
            raise RuntimeError("Browser session persistence is not configured")
        return await browser_runtime.rotate_session(
            refresh_token, db, client=session_client(request)
        )

    async def _revoke_browser_session(
        refresh_token: str,
        db: AsyncSession,
    ) -> str | None:
        """Revoke the family; how its session signed in, if it was live."""

        if browser_runtime is not None:
            return await browser_runtime.revoke_session(refresh_token, db)
        return None

    async def _revoke_all_browser_sessions(
        user_id: EntityId,
        db: AsyncSession,
    ) -> None:
        if browser_runtime is not None:
            await browser_runtime.revoke_all_sessions(user_id, db)

    # Columns an UPDATE would otherwise stamp; a sign-in must not touch them.
    unchanged_on_lock = {
        attribute.key: getattr(U, attribute.key)
        for attribute in sa_inspect(U).column_attrs
        if any(column.onupdate is not None for column in attribute.columns)
    }

    async def _lock_verified_password(
        user_id: EntityId,
        verified_hash: str,
        db: AsyncSession,
    ) -> bool:
        """Lock the user row while it still holds ``verified_hash``.

        The lock is held until the caller commits, so a password change either
        commits first, and this returns False, or waits and then revokes the
        session the caller creates.
        """
        locked = await db.execute(
            update(U)
            .where(U.id == user_id, U.password_hash == verified_hash)
            .values(password_hash=U.password_hash, **unchanged_on_lock)
            .execution_options(synchronize_session=False)
        )
        return locked.rowcount == 1

    async def register(
        payload,
        request: Request,
        response: Response = None,
        db: AsyncSession = Depends(cfg.get_db),
    ):
        _validate_browser_request(request)
        username = _registration_username(payload.username)
        if username is None:
            raise _coded_http_error(
                422,
                USERNAME_INVALID,
                f"Username must contain between {USERNAME_MIN_LENGTH} and "
                f"{USERNAME_MAX_LENGTH} letters, numbers, dots, underscores or "
                "hyphens, and start and end with a letter or number",
                params={
                    "min_length": USERNAME_MIN_LENGTH,
                    "max_length": USERNAME_MAX_LENGTH,
                },
            )
        if not _meets_password_policy(payload.password):
            raise _password_policy_violation("The password")
        if cfg.password_login_policy is not None:
            password_login_on = await cfg.password_login_policy.instance_enabled(db)
            await db.rollback()
            if not password_login_on:
                # An account made here would have a password nobody may use.
                raise _password_login_disabled()
        if registration_limiter is not None:
            _check_limit(
                registration_limiter,
                request,
                REGISTRATION_RATE_LIMITED,
                "Too many registration attempts",
            )
        invite = None
        invite_conditions = None
        typed_code = getattr(payload, "invite_code", None)
        claims_bootstrap = False
        mode = default_mode
        if bootstrap is not None and not await has_users(db, U):
            # The first account: BOOTSTRAP_CODE instead of an invite, whatever
            # the registration mode. The failure budget counts wrong codes.
            await db.rollback()
            if invite_failures is not None:
                invite_failures.check()
            if not bootstrap.matches(typed_code):
                if invite_failures is not None:
                    invite_failures.record_failure()
                raise _coded_http_error(
                    400,
                    BOOTSTRAP_CODE_INVALID,
                    "This instance has no account yet: register with its "
                    "bootstrap code",
                )
            claims_bootstrap = True
            mode = "bootstrap"
        elif Setting is not None:
            settings = await read_instance_settings(
                db, Setting, InstanceSettings(registration_mode=default_mode)
            )
            await db.rollback()
            mode = settings.registration_mode
            if mode == "invite" and Invite is None:
                mode = "closed"
        if mode == "closed":
            raise _coded_http_error(
                403, REGISTRATION_CLOSED, "Registration is closed on this instance"
            )
        if mode == "invite":
            if invite_failures is not None:
                invite_failures.check()
            if not typed_code or not typed_code.strip():
                if invite_failures is not None:
                    invite_failures.record_failure()
                raise _invite_code_invalid()
            invite_conditions = [
                _invite_code_condition(Invite, typed_code, invite_prefix),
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
                if invite_failures is not None:
                    invite_failures.record_failure()
                raise _invite_code_invalid()

        # Hash outside the invite claim transaction. A racing registration can
        # still win after the cheap precheck; the atomic UPDATE below remains
        # the authority and admits exactly one claimant.
        password_hash = await password_work_limiter.run(
            hash_password,
            payload.password,
        )

        if invite_conditions is not None:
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
                raise _invite_code_invalid()

        normalized_user = func.lower(func.trim(U.username))
        existing = (
            await db.execute(select(U).where(normalized_user == username).limit(1))
        ).scalar_one_or_none()
        if existing:
            await db.rollback()
            raise _coded_http_error(400, USERNAME_TAKEN, "Username already taken")

        user_kwargs: dict[str, Any] = {
            "username": username,
            "password_hash": password_hash,
        }
        if claims_bootstrap:
            user_kwargs["is_admin"] = True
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
            if claims_bootstrap:
                stage_bootstrap_claim(db, Setting, user.id)
                try:
                    await db.flush()
                except IntegrityError:
                    # Another first registration claimed the instance while
                    # this one hashed its password; it is the admin.
                    await db.rollback()
                    raise _coded_http_error(
                        409,
                        BOOTSTRAP_ALREADY_CLAIMED,
                        "This instance was just set up by another account: "
                        "ask its admin for an invite",
                    ) from None

            if cfg.after_register_fn is not None:
                await cfg.after_register_fn(user, db)
            if preferences_model is not None:
                await SQLPreferences(db, preferences_model).seed_detected(
                    user.id,
                    locale=signup_locale(request, getattr(payload, "locale", None)),
                    time_zone=header_time_zone(request),
                )

            if invite is not None:
                invite.used_by_user_id = user.id
            if browser_session is not None:
                (
                    browser_refresh_token,
                    browser_refresh_expires_at,
                ) = await _new_browser_session(user.id, db, request)
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            if is_unique_violation(exc):
                raise _coded_http_error(
                    409,
                    USERNAME_OR_EMAIL_TAKEN,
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
        response_model=(_TokenOut if browser_session is None else _AccessTokenOut),
    )
    async def login(
        payload: _LoginIn,
        request: Request,
        response: Response = None,
        db: AsyncSession = Depends(cfg.get_db),
    ):
        _validate_browser_request(request)
        if login_limiter is not None:
            _check_limit(
                login_limiter, request, LOGIN_RATE_LIMITED, "Too many login attempts"
            )
        policy = cfg.password_login_policy
        instance_password_login = True
        if policy is not None:
            instance_password_login = await policy.instance_enabled(db)
            await db.rollback()
            if policy.nobody_may(instance_password_login):
                raise _password_login_disabled()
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
        credentials = (
            (users[0].id, users[0].password_hash, is_account_disabled(users[0]))
            # An account made by single sign-on has no password to match.
            if len(users) == 1 and users[0].password_hash
            else None
        )
        facts = (
            policy.facts(users[0])
            if policy is not None and credentials is not None
            else None
        )
        # SQLAlchemy autobegins a read transaction for the lookup. Copy the
        # immutable credentials and release the connection before bcrypt so a
        # login burst cannot occupy the application pool with CPU-bound work.
        await db.rollback()
        # An unknown name spends the same bcrypt work as a wrong password, so
        # the response time does not tell which usernames exist.
        if credentials is None:
            await password_work_limiter.run(
                verify_password_for_unknown_user, payload.password
            )
            raise _invalid_credentials()
        password_valid = await password_work_limiter.run(
            verify_password,
            payload.password,
            credentials[1],
        )
        if not password_valid:
            raise _invalid_credentials()
        if credentials[2]:
            # Said only to the holder of the right password.
            raise _coded_http_error(
                403, ACCOUNT_DISABLED, "This account is disabled; ask an admin"
            )
        if (
            policy is not None
            and facts is not None
            and not policy.allows(instance_password_login, facts)
        ):
            # Also said only to the holder of the right password.
            raise _password_login_disabled()
        user_id = credentials[0]
        if browser_session is None:
            return _issue_legacy_auth_response(user_id)
        if not await _lock_verified_password(user_id, credentials[1], db):
            # A password change committed while bcrypt ran. Its revocation
            # only reaches sessions that already existed, so none may start.
            await db.rollback()
            raise _invalid_credentials()
        (
            browser_refresh_token,
            browser_refresh_expires_at,
        ) = await _new_browser_session(user_id, db, request)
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

        @router.post("/refresh", response_model=_AccessTokenOut)
        async def refresh_browser_session(
            request: Request,
            response: Response,
            refresh_cookie: str | None = Security(refresh_cookie_scheme),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> _AccessTokenOut:
            _validate_browser_request(request)
            if refresh_limiter is not None:
                refresh_limiter.check(request)
            # Two refresh cookies mean another host of the parent domain set
            # one; either may be the attacker's, so neither is used. Clearing
            # would delete only this host's own cookie (the other one's
            # Domain and Path are unknown) and let the next refresh use the
            # tossed one alone, so the answer clears nothing.
            if len(_cookie_values(request, browser_session.cookie_name)) > 1:
                raise _coded_http_error(
                    401,
                    REFRESH_COOKIE_AMBIGUOUS,
                    "More than one refresh cookie was sent; clear this "
                    "site's cookies and sign in again",
                    headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
                )
            try:
                if not refresh_cookie:
                    raise HTTPException(401, "Missing refresh token")
                (
                    user,
                    next_refresh_token,
                    family_expires_at,
                ) = await _rotate_browser_session(refresh_cookie, db, request)
            except HTTPException as exc:
                if exc.status_code == 401:
                    if browser_runtime is None:
                        raise RuntimeError(
                            "Browser session persistence is not configured"
                        ) from exc
                    raise browser_runtime.refresh_rejection(exc.detail) from exc
                raise
            return _issue_browser_auth_response(
                user.id,
                next_refresh_token,
                family_expires_at,
                response,
            )

        async def _revoke_presented_browser_sessions(
            request: Request,
            refresh_cookie: str | None,
            db: AsyncSession,
        ) -> set[str]:
            """Revoke the family of every refresh cookie and hint the request carries.

            Answers how the sessions it ended had signed in (``password``,
            ``sso``; empty without ``BrowserSessionSignInMixin``).

            Every occurrence, not only the last: the clear that follows reaches
            only this host's cookies, so with a tossed cookie in the header,
            revoking one family could leave the other live and alone for the
            next refresh.
            """
            family_references = dict.fromkeys(
                reference
                for reference in (
                    *_cookie_values(request, browser_session.cookie_name),
                    refresh_cookie,
                    *_cookie_values(request, browser_session.family_cookie_name),
                )
                if reference
            )
            methods: set[str] = set()
            for family_reference in family_references:
                method = await _revoke_browser_session(family_reference, db)
                if method is not None:
                    methods.add(method)
            return methods

        @router.post("/logout", response_model=_LogoutOut, response_model_exclude_none=True)
        async def logout_browser_session(
            request: Request,
            response: Response,
            refresh_cookie: str | None = Security(refresh_cookie_scheme),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> _LogoutOut:
            _validate_browser_request(request)
            methods = await _revoke_presented_browser_sessions(request, refresh_cookie, db)
            if browser_runtime is None:
                raise RuntimeError("Browser session persistence is not configured")
            browser_runtime.set_private_response_headers(response)
            browser_runtime.clear_refresh_cookie(response, clear_family=True)
            provider_logout_url = None
            if cfg.provider_logout is not None and SIGN_IN_SSO in methods:
                # After the session ended: the provider is asked nothing
                # before, and its answer cannot keep the session alive.
                provider_logout_url = await cfg.provider_logout.url()
            return _LogoutOut(ok=True, provider_logout_url=provider_logout_url)

        @router.post("/revoke-all", response_model=_LogoutOut, response_model_exclude_none=True)
        async def revoke_all_browser_sessions(
            request: Request,
            response: Response,
            user: Any = Depends(cfg.get_current_user),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> _LogoutOut:
            _validate_browser_request(request)
            await _revoke_all_browser_sessions(user.id, db)
            # Another user's tossed cookie is not among this user's sessions.
            await _revoke_presented_browser_sessions(request, None, db)
            if browser_runtime is None:
                raise RuntimeError("Browser session persistence is not configured")
            browser_runtime.set_private_response_headers(response)
            browser_runtime.clear_refresh_cookie(response, clear_family=True)
            return _LogoutOut(ok=True)

        password_change_bearer = HTTPBearer(auto_error=False)

        def _calling_browser_session(
            request: Request,
            user_id: EntityId,
            credentials: HTTPAuthorizationCredentials | None,
            refused: HTTPException | None = None,
        ) -> EntityId:
            """Return the browser session of the access token that authenticated.

            An API token has none, so a script can never change the account
            password or end a browser session, whichever user dependency the
            application configured.
            """
            if refused is None:
                refused = _coded_http_error(
                    403,
                    PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION,
                    "Only a signed-in browser session can change the password",
                )
            context = get_request_auth_context(request)
            if (context is not None and context.kind != "jwt") or credentials is None:
                raise refused
            claims = decode_token(cfg.security, credentials.credentials)
            if not claims or claims.get("type") != "access":
                raise refused
            if parse_session_id is None:
                raise RuntimeError("Browser session persistence is not configured")
            try:
                token_user_id = parse_user_id(claims["sub"])
                session_id = parse_session_id(claims["sid"])
            except KeyError, InvalidEntityId, ValueError, TypeError:
                raise refused
            if token_user_id != user_id:
                raise refused
            return session_id

        async def change_password(
            payload: _PasswordChangeIn,
            request: Request,
            user: Any = Depends(cfg.get_current_user),
            credentials: HTTPAuthorizationCredentials | None = Security(
                password_change_bearer
            ),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> Response:
            _validate_browser_request(request)
            if browser_runtime is None:
                raise RuntimeError("Browser session persistence is not configured")
            session_id = _calling_browser_session(request, user.id, credentials)
            if login_limiter is not None:
                # Every attempt spends the client's login budget, so a stolen
                # session cannot guess the password faster than a sign-in form.
                try:
                    login_limiter.check(request)
                except HTTPException as exc:
                    raise _coded_http_error(
                        429,
                        PASSWORD_CHANGE_RATE_LIMITED,
                        "Too many password attempts",
                        headers=exc.headers,
                    ) from exc
            if not _meets_password_policy(payload.new_password):
                raise _password_policy_violation("The new password")
            if payload.revoke_api_tokens and browser_runtime.token_model is None:
                # Changing the password alone would let the user believe their
                # tokens are gone.
                raise _coded_http_error(
                    422,
                    API_TOKEN_REVOCATION_UNAVAILABLE,
                    "This server cannot revoke API tokens with a password change",
                )
            user_id, verified_hash = user.id, user.password_hash
            # Release the connection before bcrypt, as login does; ``user`` is
            # expired from here on and is not read again.
            await db.rollback()
            wrong_password = _coded_http_error(
                400,
                CURRENT_PASSWORD_INVALID,
                "The current password is incorrect",
            )
            if not await password_work_limiter.run(
                verify_password,
                payload.current_password,
                verified_hash,
            ):
                raise wrong_password
            new_hash = await password_work_limiter.run(
                hash_password,
                payload.new_password,
            )
            if not await browser_runtime.change_password(
                user_id,
                session_id,
                verified_hash=verified_hash,
                new_hash=new_hash,
                db=db,
                revoke_api_tokens=payload.revoke_api_tokens,
            ):
                if not await browser_runtime.session_is_live(user_id, session_id, db):
                    raise HTTPException(401, "Browser session expired or revoked")
                # Another request replaced the password after it was verified.
                raise wrong_password
            response = Response(status_code=204)
            browser_runtime.set_private_response_headers(response)
            return response

        router.add_api_route(
            "/password",
            change_password,
            methods=["POST"],
            status_code=204,
            response_class=Response,
        )

        # ── The account's own sessions (Settings → Security → Sessions) ──
        sessions_bearer = HTTPBearer(auto_error=False)

        def _session_list_caller(
            request: Request,
            user: Any,
            credentials: HTTPAuthorizationCredentials | None,
        ) -> EntityId:
            return _calling_browser_session(
                request,
                user.id,
                credentials,
                _coded_http_error(
                    403,
                    SESSIONS_REQUIRE_BROWSER_SESSION,
                    "Only a signed-in browser session can see or end sessions",
                ),
            )

        @router.get("/sessions", response_model=list[BrowserSessionOut])
        async def list_browser_sessions(
            request: Request,
            response: Response,
            user: Any = Depends(cfg.get_current_user),
            credentials: HTTPAuthorizationCredentials | None = Security(
                sessions_bearer
            ),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> list[dict[str, Any]]:
            if browser_runtime is None:
                raise RuntimeError("Browser session persistence is not configured")
            session_id = _session_list_caller(request, user, credentials)
            browser_runtime.set_private_response_headers(response)
            return await browser_runtime.list_sessions(user.id, session_id, db)

        @router.post("/sessions/revoke-others", response_model=BrowserSessionsRevokedOut)
        async def revoke_other_browser_sessions(
            request: Request,
            response: Response,
            user: Any = Depends(cfg.get_current_user),
            credentials: HTTPAuthorizationCredentials | None = Security(
                sessions_bearer
            ),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> BrowserSessionsRevokedOut:
            _validate_browser_request(request)
            if browser_runtime is None:
                raise RuntimeError("Browser session persistence is not configured")
            session_id = _session_list_caller(request, user, credentials)
            revoked = await browser_runtime.revoke_other_sessions(user.id, session_id, db)
            browser_runtime.set_private_response_headers(response)
            return BrowserSessionsRevokedOut(ok=True, revoked=revoked)

        @router.delete("/sessions/{session_id}", response_model=OperationOkOut)
        async def revoke_browser_session(
            session_id: str,
            request: Request,
            response: Response,
            user: Any = Depends(cfg.get_current_user),
            credentials: HTTPAuthorizationCredentials | None = Security(
                sessions_bearer
            ),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> OperationOkOut:
            _validate_browser_request(request)
            if browser_runtime is None or parse_session_id is None:
                raise RuntimeError("Browser session persistence is not configured")
            calling_session_id = _session_list_caller(request, user, credentials)
            not_found = _coded_http_error(
                404, SESSION_NOT_FOUND, "No such session of yours"
            )
            try:
                target = parse_session_id(session_id)
            except InvalidEntityId, ValueError, TypeError:
                raise not_found
            # Only the caller's own rows match, so another account's session
            # is as unknown as one that never existed.
            if not await browser_runtime.revoke_owned_session(user.id, target, db):
                raise not_found
            browser_runtime.set_private_response_headers(response)
            if target == calling_session_id:
                # This browser signed itself out: its refresh cookie goes too.
                browser_runtime.clear_refresh_cookie(response, clear_family=True)
            return OperationOkOut(ok=True)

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
        request: Request = None,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        # FastAPI always passes the request; only a direct call has none.
        if login_limiter is not None and request is not None:
            # A taken email or username answers 409, so every attempt spends
            # the client's login budget: the profile form is no faster at
            # listing other accounts than the sign-in form.
            login_limiter.check(request)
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

    # The refusals of the handlers above, for the OpenAPI document of the
    # application (see dependency_error_responses). A limit that is switched
    # off and a check that only browser sessions run are left out.
    origin = (_ORIGIN_REFUSED,) if browser_runtime is not None else ()
    login_limited = (_LOGIN_RATE_LIMITED,) if login_limiter is not None else ()
    refresh_limited = (_REFRESH_RATE_LIMITED,) if refresh_limiter is not None else ()
    declare_dependency_error_responses(
        login,
        _LOGIN_REFUSED,
        *origin,
        *login_limited,
        *((_ACCOUNT_DISABLED,) if hasattr(U, "disabled_at") else ()),
    )
    declare_dependency_error_responses(
        register,
        _REGISTRATION_REFUSED,
        _REGISTRATION_INVALID,
        _REGISTRATION_CONFLICT,
        *origin,
        *((_REGISTRATION_RATE_LIMITED,) if registration_limiter is not None else ()),
        *(
            (_INVITE_FAILURES_EXHAUSTED,)
            if Invite is not None and invite_failures is not None
            else ()
        ),
        *((_REGISTRATION_CLOSED,) if Setting is not None else ()),
        *((_BOOTSTRAP_CODE_REFUSED, _BOOTSTRAP_CLAIMED) if bootstrap is not None else ()),
    )
    declare_dependency_error_responses(
        update_me,
        _PROFILE_CONFLICT,
        *((_PROFILE_RATE_LIMITED,) if login_limiter is not None else ()),
    )
    if browser_session is None:
        declare_dependency_error_responses(
            refresh, _REFRESH_REFUSED, *refresh_limited
        )
    else:
        declare_dependency_error_responses(
            refresh_browser_session,
            _BROWSER_REFRESH_REFUSED,
            *origin,
            *refresh_limited,
        )
        if origin:
            declare_dependency_error_responses(logout_browser_session, *origin)
            declare_dependency_error_responses(revoke_all_browser_sessions, *origin)
        declare_dependency_error_responses(
            list_browser_sessions, _SESSIONS_NEED_BROWSER_SESSION
        )
        declare_dependency_error_responses(
            revoke_other_browser_sessions, _SESSIONS_NEED_BROWSER_SESSION, *origin
        )
        declare_dependency_error_responses(
            revoke_browser_session,
            _SESSIONS_NEED_BROWSER_SESSION,
            _SESSION_NOT_FOUND,
            *origin,
        )
        declare_dependency_error_responses(
            change_password,
            _PASSWORD_CHANGE_NEEDS_BROWSER_SESSION,
            _CURRENT_PASSWORD_REFUSED,
            _NEW_PASSWORD_REFUSED,
            _SESSION_ENDED_MEANWHILE,
            *origin,
            *(
                (_PASSWORD_CHANGE_RATE_LIMITED,)
                if login_limiter is not None
                else ()
            ),
            *(
                (_API_TOKEN_REVOCATION_REFUSED,)
                if browser_runtime is not None and browser_runtime.token_model is None
                else ()
            ),
        )
    if Setting is not None or bootstrap is not None:

        @router.get("/registration", response_model=RegistrationOut)
        async def registration(db: AsyncSession = Depends(cfg.get_db)) -> dict:
            if bootstrap is not None and not await has_users(db, U):
                mode = "bootstrap"
            else:
                mode = (
                    await read_instance_settings(
                        db, Setting, InstanceSettings(registration_mode=default_mode)
                    )
                ).registration_mode
                if mode == "invite" and Invite is None:
                    mode = "closed"
            await db.rollback()
            return {"mode": mode, "invite_code_prefix": invite_prefix}

    if resettable:

        async def reset_password(
            payload: _PasswordResetIn,
            request: Request,
            db: AsyncSession = Depends(cfg.get_db),
        ) -> Response:
            _validate_browser_request(request)
            if login_limiter is not None:
                _check_limit(
                    login_limiter, request, LOGIN_RATE_LIMITED, "Too many login attempts"
                )
            if not _meets_password_policy(payload.new_password):
                raise _password_policy_violation("The new password")
            refused = _coded_http_error(
                400, PASSWORD_RESET_INVALID, "The reset code is wrong, used or expired"
            )
            code_hash = hash_reset_code(payload.code)
            target = (
                await db.execute(
                    select(U.id).where(
                        U.password_reset_hash == code_hash,
                        U.password_reset_expires_at > func.now(),
                        *((U.disabled_at.is_(None),) if hasattr(U, "disabled_at") else ()),
                    )
                )
            ).scalar_one_or_none()
            await db.rollback()
            if target is None:
                raise refused
            new_hash = await password_work_limiter.run(
                hash_password, payload.new_password
            )
            # Claim the code: the UPDATE matches only while it is unused, so
            # two requests with one code change the password once.
            claimed = await db.execute(
                update(U)
                .where(U.id == target, U.password_reset_hash == code_hash)
                .values(
                    password_hash=new_hash,
                    password_reset_hash=None,
                    password_reset_expires_at=None,
                )
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                await db.rollback()
                raise refused
            await revoke_user_sessions(db, BrowserSession, target)
            # A reset is how a taken-over account is recovered: where a new
            # password ends the API tokens, this one does too.
            if browser_runtime is not None and browser_runtime.revoke_tokens_on_password_change:
                await browser_runtime._revoke_api_tokens(target, db)
            await delete_user_push_subscriptions(db, cfg.push_subscription_model, target)
            await db.commit()
            return Response(status_code=204)

        router.add_api_route(
            "/password-reset",
            reset_password,
            methods=["POST"],
            status_code=204,
            response_class=Response,
        )
        declare_dependency_error_responses(
            reset_password,
            _PASSWORD_RESET_REFUSED,
            _NEW_PASSWORD_REFUSED,
            *origin,
            *((_PASSWORD_CHANGE_RATE_LIMITED,) if login_limiter is not None else ()),
        )

    router.add_api_route(
        "/register",
        register,
        methods=["POST"],
        response_model=(_TokenOut if browser_session is None else _AccessTokenOut),
    )
    router.add_api_route(
        "/me",
        update_me,
        methods=["PATCH"],
        response_model=cfg.me_response_model,
    )

    return router
