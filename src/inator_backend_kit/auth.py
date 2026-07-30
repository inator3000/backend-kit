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
"""

from __future__ import annotations

import re
from collections.abc import Awaitable
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .security import (
    SecurityConfig,
    hash_password,
    verify_password,
    make_access_token,
    make_refresh_token,
    decode_token,
)
from .api_models import AuthTokensOut
from .ids import EntityId, EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .persistence import commit_or_409, is_unique_violation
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


class _RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=1, max_length=REFRESH_TOKEN_MAX_LENGTH)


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
    router = APIRouter(prefix=prefix, tags=["auth"])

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

    def _tokens(user_id: EntityId) -> _TokenOut:
        return _TokenOut(
            access_token=make_access_token(cfg.security, user_id),
            refresh_token=make_refresh_token(cfg.security, user_id),
        )

    async def register(
        payload,
        request: Request,
        db: AsyncSession = Depends(cfg.get_db),
    ):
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
        password_hash = hash_password(payload.password)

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
        try:
            db.add(user)
            await db.flush()

            if cfg.after_register_fn is not None:
                await cfg.after_register_fn(user, db)

            if invite is not None:
                invite.used_by_user_id = user.id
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
        return _tokens(user.id)

    @router.post("/login", response_model=_TokenOut)
    async def login(
        payload: _LoginIn,
        request: Request,
        db: AsyncSession = Depends(cfg.get_db),
    ):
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
        user = users[0] if len(users) == 1 else None
        if not user or not verify_password(payload.password, user.password_hash):
            raise HTTPException(401, "Invalid credentials")
        return _tokens(user.id)

    @router.post("/refresh", response_model=_TokenOut)
    async def refresh(
        payload: _RefreshIn,
        request: Request,
        db: AsyncSession = Depends(cfg.get_db),
    ):
        if refresh_limiter is not None:
            refresh_limiter.check(request)
        decoded = decode_token(cfg.security, payload.refresh_token)
        if not decoded or decoded.get("type") != "refresh":
            raise HTTPException(401, "Invalid refresh token")
        try:
            user_id = parse_user_id(decoded["sub"])
        except KeyError, InvalidEntityId, ValueError, TypeError:
            raise HTTPException(401, "Invalid refresh token")
        user = (await db.execute(select(U).where(U.id == user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        return _tokens(user.id)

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
        "/register", register, methods=["POST"], response_model=_TokenOut
    )
    router.add_api_route(
        "/me",
        update_me,
        methods=["PATCH"],
        response_model=cfg.me_response_model,
    )

    return router
