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

from dataclasses import dataclass, field
from collections.abc import Awaitable
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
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
from .ids import EntityId, EntityIdParser, InvalidEntityId, entity_id_parser_for_model
from .persistence import commit_or_409, is_unique_violation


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
    after_register_fn: Optional[
        Callable[[Any, AsyncSession], Awaitable[Any]]
    ] = None
    me_extra_fn: Optional[
        Callable[[Any, AsyncSession], Awaitable[dict[str, Any]]]
    ] = None


class _LoginIn(BaseModel):
    username: str
    password: str


class _RefreshIn(BaseModel):
    refresh_token: str


class _TokenOut(BaseModel):
    access_token: str
    refresh_token: str


def _normalize_username(value: str) -> str:
    """Return the canonical, case-insensitive username stored by new users."""

    normalized = value.strip().lower()
    if not 2 <= len(normalized) <= 64:
        raise HTTPException(422, "Username must contain between 2 and 64 characters")
    return normalized


def _build_register_schema(extra_fields: list[str], invite_required: bool) -> type[BaseModel]:
    """Synthesize a RegisterIn pydantic model with the project's optional
    extra fields (e.g. email) tacked on, and `invite_code` only when invites
    are enabled."""
    field_map: dict[str, tuple[type, Any]] = {
        "username": (str, Field(min_length=2, max_length=64)),
        "password": (str, Field(min_length=6, max_length=255)),
    }
    if invite_required:
        field_map["invite_code"] = (str, Field(...))
    for name in extra_fields:
        field_map[name] = (Optional[str], Field(default=None))

    # pydantic v2: build model dynamically
    from pydantic import create_model
    return create_model("RegisterIn", **{k: (t, d) for k, (t, d) in field_map.items()})


def create_auth_router(cfg: AuthConfig, *, prefix: str = "/auth") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["auth"])
    RegisterIn = _build_register_schema(cfg.extra_register_fields, invite_required=cfg.invite_model is not None)
    U = cfg.user_model
    Invite = cfg.invite_model
    parse_user_id = entity_id_parser_for_model(U, cfg.id_parser)

    def _tokens(user_id: EntityId) -> _TokenOut:
        return _TokenOut(
            access_token=make_access_token(cfg.security, user_id),
            refresh_token=make_refresh_token(cfg.security, user_id),
        )

    async def register(payload, db: AsyncSession = Depends(cfg.get_db)):
        username = _normalize_username(payload.username)
        # Hash before claiming an invite so its write lock is held for the
        # shortest practical time. Claim before any SELECT so SQLite does not
        # have to upgrade a concurrent read transaction into a writer.
        password_hash = hash_password(payload.password)

        invite = None
        if Invite is not None:
            conditions = [
                Invite.code == payload.invite_code,
                Invite.used_at.is_(None),
            ]
            if hasattr(Invite, "revoked_at"):
                conditions.append(Invite.revoked_at.is_(None))
            if hasattr(Invite, "expires_at"):
                conditions.append(
                    or_(Invite.expires_at.is_(None), Invite.expires_at > func.now())
                )
            invite = (
                await db.execute(
                    update(Invite)
                    .where(*conditions)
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
    async def login(payload: _LoginIn, db: AsyncSession = Depends(cfg.get_db)):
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
    async def refresh(payload: _RefreshIn, db: AsyncSession = Depends(cfg.get_db)):
        decoded = decode_token(cfg.security, payload.refresh_token)
        if not decoded or decoded.get("type") != "refresh":
            raise HTTPException(401, "Invalid refresh token")
        try:
            user_id = parse_user_id(decoded["sub"])
        except (KeyError, InvalidEntityId, ValueError, TypeError):
            raise HTTPException(401, "Invalid refresh token")
        user = (await db.execute(select(U).where(U.id == user_id))).scalar_one_or_none()
        if not user:
            raise HTTPException(401, "User not found")
        return _tokens(user.id)

    @router.get("/me")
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
    router.add_api_route("/register", register, methods=["POST"], response_model=_TokenOut)
    router.add_api_route("/me", update_me, methods=["PATCH"])

    return router
