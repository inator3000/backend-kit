"""The instance admin's API: accounts and instance settings.

``create_admin_router(AdminConfig)`` (mounted under ``/api`` by
``setup_inator_app`` when the auth bundle has one) exposes, to admins only
(everyone else gets 403, ``admin_required``):

  GET    /admin/users                      — every account
  POST   /admin/users/{id}/disable         — sign out everywhere, end tokens, block sign-in
  POST   /admin/users/{id}/enable
  POST   /admin/users/{id}/password-reset  — a one-time reset code, answered once
  PATCH  /admin/users/{id}                 — ``{"is_admin": bool}``
  DELETE /admin/users/{id}                 — only through ``delete_user_fn``
  GET    /admin/settings                   — registration and invite settings
  PATCH  /admin/settings

The user model needs ``AdminUserFieldsMixin``; the settings live in the
``KitSettingMixin`` table (see ``kit_settings``).

The instance keeps at least one admin who can sign in: revoking, disabling
or deleting the last enabled admin answers 409 ``last_admin``, the admin's
own request included. The admin rows are locked first, so two admins
demoting each other at once leave one. An admin cannot disable or delete
their own account.

A reset code is never logged or stored: the user row keeps its SHA-256 and
the response carries the code once, for the admin to hand over. The user
sets a new password with it at ``POST /auth/password-reset``; that ends
their browser sessions.

Deleting an account is an application decision. Without ``delete_user_fn``
the route answers 409 ``user_deletion_unavailable``. The hook receives the
user and the session inside the deleting transaction, deletes or reassigns
the application's data and may raise :class:`UserDeletionRefused` with a
reason the admin sees (409 ``user_deletion_refused``); the kit then deletes
the user's sessions, tokens and the user row.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, StrictBool
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ._account_state import (
    ACCOUNT_DISABLED,
    delete_user_api_tokens,
    hash_reset_code,
    revoke_user_sessions,
)
from ._lifetimes import lifetime_duration
from .api_models import StrictResponseModel
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .ids import InvalidEntityId, entity_id_parser_for_model
from .invites import DEFAULT_INVITE_EXPIRES_IN, DEFAULT_INVITE_MAX_EXPIRES_IN
from .kit_settings import (
    InstanceSettings,
    read_instance_settings,
    write_instance_settings,
)

ADMIN_REQUIRED = "admin_required"
LAST_ADMIN = "last_admin"
OWN_ACCOUNT = "own_account"
USER_NOT_FOUND = "user_not_found"
USER_DELETION_UNAVAILABLE = "user_deletion_unavailable"
USER_DELETION_REFUSED = "user_deletion_refused"
SETTING_INVALID = "setting_invalid"

DEFAULT_PASSWORD_RESET_TTL = timedelta(hours=24)


class UserDeletionRefused(Exception):
    """Raised by ``delete_user_fn``: this account must not be deleted now."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class AdminConfig:
    """Glue for the admin router.

    user_model:      the User class, with ``AdminUserFieldsMixin``.
    setting_model:   the ``KitSettingMixin`` class.
    get_db:          FastAPI dependency yielding an AsyncSession.
    get_current_user: the JWT user dependency (API tokens do not administer).
    session_model:   the browser-session class: disabling revokes the
                     sessions, and "last seen" is their latest activity.
    token_model:     the API-token class: disabling deletes the tokens, and
                     their last use counts as seen.
    delete_user_fn:  ``async (user, db) -> None``; see the module docs.
    invite_default_expires_in / invite_max_expires_in:
                     the invites router's configured lifetimes; an admin's
                     default must fit within the maximum.
    password_reset_ttl: how long a reset code lasts (24 hours).
    """

    user_model: type
    setting_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    session_model: type | None = None
    token_model: type | None = None
    delete_user_fn: Optional[Callable[[Any, AsyncSession], Awaitable[None]]] = None
    invite_default_expires_in: str = DEFAULT_INVITE_EXPIRES_IN
    invite_max_expires_in: str | None = DEFAULT_INVITE_MAX_EXPIRES_IN
    invite_has_expiry: bool = True
    password_reset_ttl: timedelta = DEFAULT_PASSWORD_RESET_TTL


class AdminUserOut(StrictResponseModel):
    id: str
    username: str
    created: str | None
    last_seen: str | None
    is_admin: bool
    disabled: bool


class PasswordResetOut(StrictResponseModel):
    """The reset code, shown to the admin once; it is stored only hashed."""

    code: str
    expires: str


class AdminSettingsOut(StrictResponseModel):
    registration_mode: Literal["invite", "open", "closed"]
    invite_creators: Literal["admins", "all"]
    invite_default_expires_in: str
    invite_max_expires_in: str | None


class _AdminUserPatch(BaseModel):
    is_admin: StrictBool


class _AdminSettingsPatch(BaseModel):
    registration_mode: Optional[Literal["invite", "open", "closed"]] = None
    invite_creators: Optional[Literal["admins", "all"]] = None
    invite_default_expires_in: Optional[str] = None


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code, {"code": code, "message": message})


_ADMIN_REQUIRED = DependencyErrorResponse(
    403, "The caller is not an admin", codes=(ADMIN_REQUIRED,)
)
_USER_NOT_FOUND = DependencyErrorResponse(
    404, "No such account", codes=(USER_NOT_FOUND,)
)
_LAST_ADMIN = DependencyErrorResponse(
    409,
    "The change would leave the instance without an enabled admin, or "
    "targets the caller's own account",
    codes=(LAST_ADMIN, OWN_ACCOUNT),
)
_DELETION_REFUSED = DependencyErrorResponse(
    409,
    "The application keeps this account, or deletes no accounts",
    codes=(USER_DELETION_REFUSED, USER_DELETION_UNAVAILABLE, LAST_ADMIN, OWN_ACCOUNT),
)
_SETTING_REFUSED = DependencyErrorResponse(
    400, "The setting value is not accepted", codes=(SETTING_INVALID,)
)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def create_admin_router(cfg: AdminConfig, *, prefix: str = "/admin") -> APIRouter:
    U = cfg.user_model
    Setting = cfg.setting_model
    Session = cfg.session_model
    Token = cfg.token_model
    missing = [
        name
        for name in ("is_admin", "disabled_at", "password_reset_hash", "password_reset_expires_at")
        if not hasattr(U, name)
    ]
    if missing:
        raise ValueError(
            f"{U.__name__} needs AdminUserFieldsMixin for the admin router: "
            f"missing {', '.join(missing)}"
        )
    max_ttl = (
        None
        if cfg.invite_max_expires_in is None
        else lifetime_duration(cfg.invite_max_expires_in)
    )
    parse_user_id = entity_id_parser_for_model(U)
    router = APIRouter(prefix=prefix, tags=["admin"])

    async def require_admin(user: Any = Depends(cfg.get_current_user)) -> Any:
        if not getattr(user, "is_admin", False):
            raise _error(403, ADMIN_REQUIRED, "Only an admin may do this")
        return user

    declare_dependency_error_responses(require_admin, _ADMIN_REQUIRED)

    async def _last_seen(db: AsyncSession) -> dict[Any, datetime]:
        seen: dict[Any, datetime] = {}

        def note(rows: Any) -> None:
            for user_id, when in rows:
                if when is None:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if user_id not in seen or when > seen[user_id]:
                    seen[user_id] = when

        if Session is not None:
            note(
                await db.execute(
                    select(Session.user_id, func.max(Session.updated_at)).group_by(
                        Session.user_id
                    )
                )
            )
        if Token is not None and hasattr(Token, "last_used_at"):
            note(
                await db.execute(
                    select(Token.user_id, func.max(Token.last_used_at)).group_by(
                        Token.user_id
                    )
                )
            )
        return seen

    def _out(user: Any, seen: dict[Any, datetime]) -> dict:
        return {
            "id": str(user.id),
            "username": user.username,
            "created": _iso(getattr(user, "created_at", None)),
            "last_seen": _iso(seen.get(user.id)),
            "is_admin": bool(user.is_admin),
            "disabled": user.disabled_at is not None,
        }

    async def _target(db: AsyncSession, user_id: str, *, lock: bool = False) -> Any:
        try:
            parsed = parse_user_id(user_id)
        except (InvalidEntityId, ValueError, TypeError):
            raise _error(404, USER_NOT_FOUND, "No such account") from None
        query = select(U).where(U.id == parsed)
        if lock:
            query = query.with_for_update()
        user = (await db.execute(query)).scalar_one_or_none()
        if user is None:
            raise _error(404, USER_NOT_FOUND, "No such account")
        return user

    async def _keep_an_admin(db: AsyncSession, target: Any) -> None:
        """409 unless an enabled admin other than ``target`` remains.

        Locks every enabled admin row first: a concurrent demotion waits
        here and then counts what this one left.
        """

        admins = (
            await db.execute(
                select(U.id)
                .where(U.is_admin.is_(True), U.disabled_at.is_(None))
                .order_by(U.id)
                .with_for_update()
            )
        ).scalars().all()
        if not target.is_admin or target.disabled_at is not None:
            return
        if not [admin for admin in admins if admin != target.id]:
            raise _error(
                409,
                LAST_ADMIN,
                "This is the instance's last admin; make another account an admin first",
            )

    async def _snapshot(db: AsyncSession, user: Any) -> dict:
        await db.refresh(user)
        return _out(user, await _last_seen(db))

    @router.get("/users", response_model=list[AdminUserOut])
    async def list_users(
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> list[dict]:
        users = (await db.execute(select(U).order_by(U.created_at, U.id))).scalars().all()
        seen = await _last_seen(db)
        return [_out(user, seen) for user in users]

    @router.post("/users/{user_id}/disable", response_model=AdminUserOut)
    async def disable_user(
        user_id: str,
        admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        target = await _target(db, user_id)
        if target.id == admin.id:
            raise _error(409, OWN_ACCOUNT, "You cannot disable your own account")
        await _keep_an_admin(db, target)
        target = await _target(db, user_id, lock=True)
        if target.disabled_at is None:
            target.disabled_at = datetime.now(timezone.utc)
        target.password_reset_hash = None
        target.password_reset_expires_at = None
        await revoke_user_sessions(db, Session, target.id)
        await delete_user_api_tokens(db, Token, target.id)
        await db.commit()
        return await _snapshot(db, target)

    @router.post("/users/{user_id}/enable", response_model=AdminUserOut)
    async def enable_user(
        user_id: str,
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        target = await _target(db, user_id, lock=True)
        target.disabled_at = None
        await db.commit()
        return await _snapshot(db, target)

    @router.post("/users/{user_id}/password-reset", response_model=PasswordResetOut)
    async def issue_password_reset(
        user_id: str,
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        target = await _target(db, user_id, lock=True)
        if target.disabled_at is not None:
            raise _error(
                409, ACCOUNT_DISABLED, "Enable the account before resetting its password"
            )
        code = secrets.token_urlsafe(24)
        expires_at = datetime.now(timezone.utc) + cfg.password_reset_ttl
        # One live code per account: a new one replaces the last.
        target.password_reset_hash = hash_reset_code(code)
        target.password_reset_expires_at = expires_at
        await db.commit()
        return {"code": code, "expires": expires_at.isoformat()}

    @router.patch("/users/{user_id}", response_model=AdminUserOut)
    async def update_user(
        user_id: str,
        payload: _AdminUserPatch,
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        target = await _target(db, user_id)
        if not payload.is_admin:
            await _keep_an_admin(db, target)
        target = await _target(db, user_id, lock=True)
        target.is_admin = payload.is_admin
        await db.commit()
        return await _snapshot(db, target)

    async def delete_user(
        user_id: str,
        admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> Response:
        if cfg.delete_user_fn is None:
            raise _error(
                409,
                USER_DELETION_UNAVAILABLE,
                "This application does not delete accounts; disable it instead",
            )
        target = await _target(db, user_id)
        if target.id == admin.id:
            raise _error(409, OWN_ACCOUNT, "You cannot delete your own account")
        await _keep_an_admin(db, target)
        target = await _target(db, user_id, lock=True)
        try:
            await cfg.delete_user_fn(target, db)
        except UserDeletionRefused as refusal:
            await db.rollback()
            raise _error(409, USER_DELETION_REFUSED, refusal.reason) from None
        if Session is not None:
            await db.execute(delete(Session).where(Session.user_id == target.id))
        await delete_user_api_tokens(db, Token, target.id)
        await db.delete(target)
        await db.commit()
        return Response(status_code=204)

    router.add_api_route(
        "/users/{user_id}",
        delete_user,
        methods=["DELETE"],
        status_code=204,
        response_class=Response,
    )

    def _settings_out(settings: InstanceSettings) -> dict:
        return {
            "registration_mode": settings.registration_mode,
            "invite_creators": settings.invite_creators,
            "invite_default_expires_in": settings.invite_default_expires_in
            or cfg.invite_default_expires_in,
            "invite_max_expires_in": cfg.invite_max_expires_in,
        }

    @router.get("/settings", response_model=AdminSettingsOut)
    async def read_settings(
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        return _settings_out(await read_instance_settings(db, Setting))

    @router.patch("/settings", response_model=AdminSettingsOut)
    async def update_settings(
        payload: _AdminSettingsPatch,
        _admin: Any = Depends(require_admin),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        changes = payload.model_dump(exclude_none=True)
        lifetime = changes.get("invite_default_expires_in")
        if lifetime is not None:
            try:
                ttl = lifetime_duration(lifetime)
            except ValueError:
                raise _error(
                    400, SETTING_INVALID, "Use a lifetime such as 7d, 1y or never"
                ) from None
            if ttl is not None and not cfg.invite_has_expiry:
                raise _error(400, SETTING_INVALID, "Invites on this server cannot expire")
            if max_ttl is not None and (ttl is None or ttl > max_ttl):
                raise _error(
                    400,
                    SETTING_INVALID,
                    f"Invites can last at most {cfg.invite_max_expires_in}",
                )
        await write_instance_settings(db, Setting, **changes)
        await db.commit()
        return _settings_out(await read_instance_settings(db, Setting))

    for route in (disable_user, update_user):
        declare_dependency_error_responses(route, _USER_NOT_FOUND, _LAST_ADMIN)
    declare_dependency_error_responses(enable_user, _USER_NOT_FOUND)
    declare_dependency_error_responses(
        issue_password_reset,
        _USER_NOT_FOUND,
        DependencyErrorResponse(
            409, "The account is disabled", codes=(ACCOUNT_DISABLED,)
        ),
    )
    declare_dependency_error_responses(delete_user, _USER_NOT_FOUND, _DELETION_REFUSED)
    declare_dependency_error_responses(update_settings, _SETTING_REFUSED)
    return router
