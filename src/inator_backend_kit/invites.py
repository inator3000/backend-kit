"""Invite-code helpers: bootstrap + management router.

`create_invites_router(InvitesConfig)` exposes:

  GET    /invites           — list (with status derived from used_at / revoked_at / expires_at)
  POST   /invites           — generate a new invite (an optional note)
  DELETE /invites/{code}    — revoke (soft, sets revoked_at)
  DELETE /invites/by-id/{id} — revoke by id (for a table that keeps hashes)
  GET    /invites/settings  — whether the caller may create one
                              (with a ``setting_model``)

An invite lasts ``INVITE_TTL_DAYS`` days (a whole number, at least 1; 7 when
unset), read from the environment when the router is built: 0, a negative
number or anything that is not a whole number refuses to start. Nothing else sets it: not the application's code, not an admin, not
the request (a POST that sends a lifetime is refused as an unknown field).

An invite model with ``code_hint`` (``InviteCodeHintMixin``) stores hashes:
see ``invite_codes``. A list then names each invite by ``id`` and ``hint``,
and only the POST that creates one answers its code.

The project's `InviteCode` model must expose:
  code, created_at, used_at, used_by_user_id, created_by_user_id

…and `expires_at`, which holds INVITE_TTL_DAYS: the router refuses to build
for a model without it. It may expose note and revoked_at; the kit uses them
when present.
"""
from __future__ import annotations

import re
import secrets
import warnings
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ._lifetimes import lifetime_duration
from .bootstrap_invite import MODULE_COMMAND, operator_command
from .datetimes import is_expired
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .api_models import HashedInviteOut, InviteOut, InviteSettingsOut, OperationOkOut
from .ids import InvalidEntityId, entity_id_parser_for_model
from .invite_codes import (
    DEFAULT_INVITE_CODE_PREFIX,
    INVITE_CODE_ALPHABET as INVITE_CODE_ALPHABET,
    INVITE_CODE_GROUP_LENGTH as INVITE_CODE_GROUP_LENGTH,
    INVITE_CODE_GROUPS as INVITE_CODE_GROUPS,
    generate_invite_code,
    hash_invite_code,
    invite_code_hint,
    plaintext_invite_code_candidates,
    stores_invite_hash,
    validated_invite_code_prefix,
)
from .env import env_int
from .kit_settings import InstanceSettings, read_instance_settings
from .validation import StrictRequestModel, bounded_string, validate_storable_text


INVITE_TTL_ENV = "INVITE_TTL_DAYS"
DEFAULT_INVITE_TTL_DAYS = 7


def invite_ttl_days(*, environ: Mapping[str, str] | None = None) -> int:
    """How many days a new invite lasts: ``INVITE_TTL_DAYS``, at least 1, 7 when unset.

    0, a negative number or a value that is not a whole number raises
    ``RuntimeError`` naming the variable, so the server does not start with
    it. There is no upper limit but the calendar's: a lifetime that reaches
    past the last date a datetime holds (year 9999) is refused the same way.
    """

    days = env_int(INVITE_TTL_ENV, DEFAULT_INVITE_TTL_DAYS, minimum=1, environ=environ)
    try:
        datetime.now(timezone.utc) + timedelta(days=days)
    except OverflowError:
        raise RuntimeError(
            f"{INVITE_TTL_ENV}={days} reaches past the last date this server can store"
        ) from None
    return days


DEFAULT_INVITE_MAX_UNUSED_PER_USER = 5


DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN = "7d"
BOOTSTRAP_INVITE_COMMAND = MODULE_COMMAND


async def ensure_first_invite(
    db: AsyncSession,
    invite_model: type,
    *,
    log_prefix: str = "[backend-kit]",
    expires_in: str = DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN,
) -> str | None:
    """Seed the bootstrap invite while nobody can get into the install yet.

    A bootstrap invite has no creator. One is inserted when no invite was
    ever redeemed and none can be redeemed now: an empty table, or an earlier
    bootstrap invite that expired or was revoked before anyone used it (the
    next start seeds a fresh one). Once any invite has been redeemed, nothing
    is ever inserted again.

    It expires after ``expires_in`` ("<n>d", "<n>y" or "never"; 7 days by
    default) when the model has an ``expires_at`` column. The code is never
    printed or logged: the log line names the command that prints it from
    the database (:data:`BOOTSTRAP_INVITE_COMMAND`, run by the interpreter
    that runs the app). Returns the code, or None when
    nothing was inserted.

    Deprecated: an application that passes ``bootstrap=bootstrap_from_env()``
    to ``create_auth_bundle`` registers its first account with
    ``BOOTSTRAP_CODE`` instead, and ``setup_inator_app`` no longer seeds an
    invite for it. A table that keeps hashes cannot hold this invite.
    """
    warnings.warn(
        "ensure_first_invite is deprecated: pass bootstrap=bootstrap_from_env() "
        "to create_auth_bundle and set BOOTSTRAP_CODE for the first account",
        DeprecationWarning,
        stacklevel=2,
    )
    return await _ensure_first_invite(
        db, invite_model, log_prefix=log_prefix, expires_in=expires_in
    )


async def _ensure_first_invite(
    db: AsyncSession,
    invite_model: type,
    *,
    log_prefix: str,
    expires_in: str,
) -> str | None:
    """``ensure_first_invite`` without its deprecation warning, for the
    applications ``setup_inator_app`` still seeds an invite for."""
    if stores_invite_hash(invite_model):
        raise ValueError(
            f"{invite_model.__name__} keeps invite hashes, so the bootstrap "
            "invite could not be printed: use bootstrap=bootstrap_from_env()"
        )
    ttl = _configured_bootstrap_expiry(expires_in)
    redeemed = await db.execute(
        select(invite_model.used_at).where(invite_model.used_at.is_not(None)).limit(1)
    )
    if redeemed.first() is not None:
        return None
    unused = (
        await db.execute(select(invite_model).where(invite_model.used_at.is_(None)))
    ).scalars()
    if any(_redeemable(invite) for invite in unused):
        return None
    code = secrets.token_urlsafe(16)
    values: dict[str, Any] = {"code": code}
    expires_at = None
    if ttl is not None and hasattr(invite_model, "expires_at"):
        expires_at = datetime.now(timezone.utc) + ttl
        values["expires_at"] = expires_at
    db.add(invite_model(**values))
    await db.commit()
    lifetime = (
        "never expires"
        if expires_at is None
        else f"expires {expires_at.strftime('%Y-%m-%d %H:%M')} UTC"
    )
    print(
        f"{log_prefix} Bootstrap invite generated ({lifetime}). "
        f"Print it in the app container with: {operator_command()}",
        flush=True,
    )
    return code


def _configured_bootstrap_expiry(value: object) -> Optional[timedelta]:
    if isinstance(value, str) and value:
        try:
            ttl = lifetime_duration(value)
            if ttl is not None:
                _ = datetime.now(timezone.utc) + ttl  # a lifetime past datetime.max
            return ttl
        except (ValueError, OverflowError):
            pass
    raise ValueError(
        f"bootstrap invite expires_in={value!r} is not a lifetime: use '<n>d', "
        "'<n>y' or 'never'"
    )


def _redeemable(invite: Any) -> bool:
    return (
        getattr(invite, "used_at", None) is None
        and getattr(invite, "revoked_at", None) is None
        and not is_expired(getattr(invite, "expires_at", None))
    )


@dataclass
class InvitesConfig:
    """Glue for the invites router.

    invite_model:     SQLAlchemy InviteCode class.
    user_model:       SQLAlchemy User class (used to resolve redeemed_as username).
    get_db:           FastAPI dep yielding AsyncSession.
    get_current_user: dep returning the authed User (creator on POST, scope on
                      GET/DELETE).
    admin_sees_all:   if True, admins (User.is_admin == True) see every invite,
                      not just their own. Defaults to True.
    response_model:   optional replacement for the invite response contract.
    max_unused_per_user:
                      how many unused invites (not redeemed, not revoked, not
                      expired) one creator may hold; the next POST gets 409
                      until one of them is redeemed, revoked or expires.
                      Defaults to 5, for admins too; None removes the cap.
    invite_code_prefix:
                      the application's short name that starts each code
                      (``THING-XXXX-XXXX-XXXX``). ``"WI"`` by default.
    setting_model:    the ``KitSettingMixin`` model. With it
                      ``invites.creators`` decides who may POST (403 for the
                      others).

    An invite lasts INVITE_TTL_DAYS (see the module); nothing here sets it.
    """
    invite_model: type
    user_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    admin_sees_all: bool = True
    response_model: type[BaseModel] | None = None
    max_unused_per_user: int | None = DEFAULT_INVITE_MAX_UNUSED_PER_USER
    invite_code_prefix: str = DEFAULT_INVITE_CODE_PREFIX
    setting_model: type | None = None


# What the invite routes answer when they refuse a request themselves.
_UNUSED_INVITE_CAP_REACHED = DependencyErrorResponse(
    409, "The user already has the allowed number of unused invites"
)
_INVITE_NOT_FOUND = DependencyErrorResponse(404, "The user has no such invite")
_INVITE_ALREADY_CLOSED = DependencyErrorResponse(
    400, "The invite was already redeemed or revoked"
)
_INVITE_CREATION_FORBIDDEN = DependencyErrorResponse(
    403, "Only admins may create invites on this instance"
)


def _generate_code(prefix: str = DEFAULT_INVITE_CODE_PREFIX) -> str:
    """``WI-7HX9-AS3K-M2QD``: 12 characters of a 32-letter alphabet, 60 bits.

    Grouped by four for reading aloud and typing. Codes from older kits
    (``WI-7HX9-AS``, 30 bits) still redeem.
    """
    return generate_invite_code(prefix)


def _invite_code_condition(invite_model: type, typed: str, prefix: str) -> Any:
    """The WHERE clause that finds the invite a person typed, in either table."""

    if stores_invite_hash(invite_model):
        return invite_model.code == hash_invite_code(typed, prefix)
    return invite_model.code.in_(plaintext_invite_code_candidates(typed, prefix))


# A code this kit generated, in any case: WI-XXXX-XX (older kits) or
# WI-XXXX-XXXX-XXXX.
_KIT_CODE_RE = re.compile(
    rf"WI-[{INVITE_CODE_ALPHABET}]{{4}}-[{INVITE_CODE_ALPHABET}]{{2}}"
    rf"|WI-[{INVITE_CODE_ALPHABET}]{{4}}(?:-[{INVITE_CODE_ALPHABET}]{{4}}){{2}}"
)


def _normalize_invite_code(typed: str) -> str:
    """The code a person meant: without surrounding whitespace, and upper
    case when it has the shape of a kit-generated code.

    Other codes, such as the mixed-case bootstrap invite or codes an
    application inserts itself, keep their case.
    """
    code = typed.strip()
    upper = code.upper()
    return upper if _KIT_CODE_RE.fullmatch(upper) else code


def _status(inv: Any) -> str:
    if getattr(inv, "revoked_at", None) is not None:
        return "revoked"
    if inv.used_at is not None:
        return "redeemed"
    exp = getattr(inv, "expires_at", None)
    if is_expired(exp):
        return "expired"
    return "unused"


class _GenerateInviteIn(StrictRequestModel):
    # No lifetime: INVITE_TTL_DAYS. An unknown field (an old client's
    # expiresIn) is refused with 422.
    note: Optional[
        Annotated[str, bounded_string(max_length=128, single_line=True)]
    ] = None


def create_invites_router(cfg: InvitesConfig, *, prefix: str = "/invites") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["invites"])
    Invite = cfg.invite_model
    User = cfg.user_model
    hashed = stores_invite_hash(Invite)
    response_model = cfg.response_model or (HashedInviteOut if hashed else InviteOut)
    prefix = validated_invite_code_prefix(cfg.invite_code_prefix)
    Setting = cfg.setting_model
    if not hasattr(Invite, "expires_at"):
        raise ValueError(
            f"Invites last {INVITE_TTL_ENV} days, which needs an expires_at "
            f"column on {Invite.__name__}"
        )
    ttl = timedelta(days=invite_ttl_days())
    cap = cfg.max_unused_per_user
    if cap is not None:
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            raise ValueError(
                f"InvitesConfig.max_unused_per_user={cap!r} must be a positive "
                "integer or None"
            )
        missing = [
            name
            for name in ("created_by_user_id", "used_at")
            if not hasattr(Invite, name)
        ]
        if missing:
            raise ValueError(
                "InvitesConfig.max_unused_per_user counts unused invites by "
                f"{', '.join(missing)}, which {Invite.__name__} does not have"
            )

    def _unused_invites_of(creator_id: Any) -> list[Any]:
        """Invites the creator could still hand out: the ones the cap counts."""
        conditions = [
            Invite.created_by_user_id == creator_id,
            Invite.used_at.is_(None),
        ]
        if hasattr(Invite, "revoked_at"):
            conditions.append(Invite.revoked_at.is_(None))
        if hasattr(Invite, "expires_at"):
            conditions.append(
                or_(Invite.expires_at.is_(None), Invite.expires_at > func.now())
            )
        return conditions

    # When it was revoked (or deleted once expired), for the list to tell the
    # two apart; only for a response model that names the field, so an
    # application's own strict model keeps its contract.
    shows_revoked = "revoked_at" in response_model.model_fields

    def _revoked(inv: Any) -> dict:
        if not shows_revoked:
            return {}
        at = getattr(inv, "revoked_at", None)
        return {"revoked_at": at.isoformat() if at else None}

    async def _to_dict(db: AsyncSession, inv: Any) -> dict:
        redeemed_as: Optional[str] = None
        if inv.used_by_user_id is not None:
            u = (await db.execute(select(User).where(User.id == inv.used_by_user_id))).scalar_one_or_none()
            if u is not None:
                redeemed_as = u.username
        if hashed:
            return {
                "id":          str(inv.id),
                "code":        None,
                "hint":        inv.code_hint,
                "note":        getattr(inv, "note", None) or "",
                "status":      _status(inv),
                "created":     inv.created_at.isoformat() if inv.created_at else None,
                "expires":     inv.expires_at.isoformat() if getattr(inv, "expires_at", None) else None,
                "redeemed_at": inv.used_at.isoformat() if inv.used_at else None,
                "redeemed_as": redeemed_as,
                **_revoked(inv),
            }
        return {
            "code":         inv.code,
            "note":         getattr(inv, "note", None) or "",
            "status":       _status(inv),
            "created":      inv.created_at.isoformat() if inv.created_at else None,
            "expires":      inv.expires_at.isoformat() if getattr(inv, "expires_at", None) else None,
            "redeemed_at":  inv.used_at.isoformat() if inv.used_at else None,
            "redeemed_as":  redeemed_as,
            **_revoked(inv),
        }

    @router.get("", response_model=list[response_model])
    async def list_invites(
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> list[dict]:
        q = select(Invite).order_by(Invite.id.desc())
        if not (cfg.admin_sees_all and getattr(user, "is_admin", False)):
            q = q.where(Invite.created_by_user_id == user.id)
        rows = (await db.execute(q)).scalars().all()
        return [await _to_dict(db, r) for r in rows]

    async def _settings(db: AsyncSession) -> InstanceSettings:
        if Setting is None:
            # No settings table: no admin can choose, so every user keeps
            # the invites they always could make.
            return InstanceSettings(invite_creators="all")
        return await read_instance_settings(db, Setting)

    def _may_create(settings: InstanceSettings, user: Any) -> bool:
        return settings.invite_creators == "all" or bool(getattr(user, "is_admin", False))

    @router.post("", response_model=response_model)
    async def create_invite(
        payload: _GenerateInviteIn,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        settings = await _settings(db)
        if not _may_create(settings, user):
            raise HTTPException(403, "Only admins may create invites on this instance")
        expires_at = datetime.now(timezone.utc) + ttl
        if cap is not None:
            # Serialise this creator's count-then-insert. On PostgreSQL the row
            # lock makes a concurrent POST by the same user wait here until this
            # transaction ends, so its count sees this insert. SQLite renders no
            # FOR clause and does not serialise the two statements.
            await db.execute(
                select(User.id)
                .where(User.id == user.id)
                .with_for_update(key_share=True)
            )
            unused = await db.scalar(
                select(func.count())
                .select_from(Invite)
                .where(*_unused_invites_of(user.id))
            )
            if unused >= cap:
                noun = "invite" if unused == 1 else "invites"
                raise HTTPException(
                    409,
                    f"You already have {unused} unused {noun} (limit {cap}). "
                    "Revoke one or wait for one to expire.",
                )
        code = _generate_code(prefix)
        kwargs: dict[str, Any] = {
            "code": hash_invite_code(code, prefix) if hashed else code,
            "created_by_user_id": user.id,
        }
        if hashed:
            kwargs["code_hint"] = invite_code_hint(code, prefix)
        if hasattr(Invite, "note") and payload.note:
            kwargs["note"] = payload.note.strip()
        kwargs["expires_at"] = expires_at
        inv = Invite(**kwargs)
        db.add(inv)
        await db.commit()
        await db.refresh(inv)
        created = await _to_dict(db, inv)
        if hashed:
            # The one answer that carries the code: the table keeps none.
            created["code"] = code
        return created

    refusals = (
        *((_UNUSED_INVITE_CAP_REACHED,) if cap is not None else ()),
        *((_INVITE_CREATION_FORBIDDEN,) if Setting is not None else ()),
    )
    if refusals:
        declare_dependency_error_responses(create_invite, *refusals)

    if Setting is not None:

        @router.get("/settings", response_model=InviteSettingsOut)
        async def invite_settings(
            user: Any = Depends(cfg.get_current_user),
            db: AsyncSession = Depends(cfg.get_db),
        ) -> dict:
            settings = await _settings(db)
            return {"can_create": _may_create(settings, user)}

    async def _revoke(db: AsyncSession, user: Any, match: Any) -> dict:
        conditions = [match, Invite.used_at.is_(None)]
        is_admin = cfg.admin_sees_all and bool(getattr(user, "is_admin", False))
        if not is_admin:
            conditions.append(Invite.created_by_user_id == user.id)

        if hasattr(Invite, "revoked_at"):
            conditions.append(Invite.revoked_at.is_(None))
            statement = (
                update(Invite)
                .where(*conditions)
                .values(revoked_at=func.now())
                .returning(Invite.id)
            )
        else:
            statement = delete(Invite).where(*conditions).returning(Invite.id)

        revoked_id = (await db.execute(statement)).scalar_one_or_none()
        if revoked_id is None:
            row = (await db.execute(select(Invite).where(match))).scalar_one_or_none()
            # Another user's code answers exactly as a missing one: a 403
            # would confirm that a guessed code exists.
            if row is None or (row.created_by_user_id != user.id and not is_admin):
                raise HTTPException(404, "Invite not found")
            if row.used_at is not None:
                raise HTTPException(400, "Invite already redeemed")
            raise HTTPException(400, "Invite already revoked")
        await db.commit()
        return {"ok": True}

    parse_invite_id = entity_id_parser_for_model(Invite)

    @router.delete("/by-id/{invite_id}", response_model=OperationOkOut)
    async def revoke_invite_by_id(
        invite_id: str,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        try:
            parsed = parse_invite_id(invite_id)
        except (InvalidEntityId, ValueError, TypeError):
            raise HTTPException(404, "Invite not found") from None
        return await _revoke(db, user, Invite.id == parsed)

    @router.delete("/{code}", response_model=OperationOkOut)
    async def revoke_invite(
        code: str,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        try:
            validate_storable_text(code)
        except ValueError:
            # No code holds a NUL; PostgreSQL would refuse the lookup (500).
            raise HTTPException(404, "Invite not found") from None
        return await _revoke(db, user, _invite_code_condition(Invite, code, prefix))

    declare_dependency_error_responses(
        revoke_invite, _INVITE_NOT_FOUND, _INVITE_ALREADY_CLOSED
    )
    declare_dependency_error_responses(
        revoke_invite_by_id, _INVITE_NOT_FOUND, _INVITE_ALREADY_CLOSED
    )
    return router
