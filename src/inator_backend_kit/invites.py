"""Invite-code helpers: bootstrap + management router.

`create_invites_router(InvitesConfig)` exposes:

  GET    /invites           — list (with status derived from used_at / revoked_at / expires_at)
  POST   /invites           — generate a new invite (optional note + expiresIn)
  DELETE /invites/{code}    — revoke (soft, sets revoked_at)

The project's `InviteCode` model must expose:
  code, created_at, used_at, used_by_user_id, created_by_user_id

…and may optionally expose any of: note, expires_at, revoked_at.
The kit uses them when present and falls back gracefully otherwise, except
that an invite lifetime needs `expires_at`: the router refuses to build when
an expiry is configured for a model without it.
"""
from __future__ import annotations

import re
import secrets
import shlex
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ._lifetimes import (
    LIFETIME_RE,
    expires_at_after,
    lifetime_duration,
    parse_expires_in,
)
from .datetimes import is_expired
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .api_models import InviteOut, OperationOkOut


DEFAULT_INVITE_EXPIRES_IN = "7d"
DEFAULT_INVITE_MAX_EXPIRES_IN = "30d"
DEFAULT_INVITE_MAX_UNUSED_PER_USER = 5


DEFAULT_BOOTSTRAP_INVITE_EXPIRES_IN = "7d"
BOOTSTRAP_INVITE_COMMAND = "python -m inator_backend_kit.bootstrap_invite"


def _bootstrap_invite_command() -> str:
    """The command that prints the code, run by this process's interpreter.

    An app image keeps the kit in a venv that is not on ``PATH``, and
    ``docker compose exec`` skips the image's entrypoint, so a bare
    ``python`` there cannot import the kit. The interpreter running the app
    can, wherever it lives.
    """
    if not sys.executable:
        return BOOTSTRAP_INVITE_COMMAND
    return f"{shlex.quote(sys.executable)} -m inator_backend_kit.bootstrap_invite"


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
    """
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
        f"Print it in the app container with: {_bootstrap_invite_command()}",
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
    default_expires_in:
                      lifetime of an invite whose POST omits expiresIn or
                      sends it empty: "<n>d", "<n>y" or "never". Defaults to
                      7 days. Anything but "never" needs an `expires_at`
                      column on the invite model; the router refuses to build
                      without one.
    max_expires_in:   longest lifetime a POST may ask for. A longer request,
                      "never" included, is refused with 400, for admins too.
                      Defaults to 30 days; None removes the limit. The
                      default_expires_in must fit within it.
    max_unused_per_user:
                      how many unused invites (not redeemed, not revoked, not
                      expired) one creator may hold; the next POST gets 409
                      until one of them is redeemed, revoked or expires.
                      Defaults to 5, for admins too; None removes the cap.
    """
    invite_model: type
    user_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    admin_sees_all: bool = True
    response_model: type[BaseModel] | None = None
    default_expires_in: str = DEFAULT_INVITE_EXPIRES_IN
    max_expires_in: str | None = DEFAULT_INVITE_MAX_EXPIRES_IN
    max_unused_per_user: int | None = DEFAULT_INVITE_MAX_UNUSED_PER_USER


def _configured_expiry(name: str, value: object) -> Optional[timedelta]:
    """Parse an InvitesConfig expiry at wiring time, raising ValueError."""
    if isinstance(value, str) and value:
        try:
            return lifetime_duration(value)
        except ValueError:
            pass
    raise ValueError(
        f"InvitesConfig.{name}={value!r} is not a lifetime: use '<n>d', "
        "'<n>y' or 'never'"
    )


def _lifetime_label(value: str) -> str:
    """'30d' -> '30 days', '1y' -> '1 year'."""
    count, unit = LIFETIME_RE.match(value).groups()
    noun = "day" if unit == "d" else "year"
    return f"{int(count)} {noun}" + ("" if int(count) == 1 else "s")


# What the invite routes answer when they refuse a request themselves.
_LIFETIME_REFUSED = DependencyErrorResponse(
    400, "expires_in is not a lifetime this server accepts for an invite"
)
_UNUSED_INVITE_CAP_REACHED = DependencyErrorResponse(
    409, "The user already has the allowed number of unused invites"
)
_INVITE_NOT_FOUND = DependencyErrorResponse(404, "The user has no such invite")
_INVITE_ALREADY_CLOSED = DependencyErrorResponse(
    400, "The invite was already redeemed or revoked"
)

INVITE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
INVITE_CODE_GROUPS = 3
INVITE_CODE_GROUP_LENGTH = 4


def _generate_code() -> str:
    """``WI-7HX9-AS3K-M2QD``: 12 characters of a 32-letter alphabet, 60 bits.

    Grouped by four for reading aloud and typing. Codes from older kits
    (``WI-7HX9-AS``, 30 bits) still redeem: redemption compares the stored
    code, never its shape.
    """
    groups = (
        "".join(
            secrets.choice(INVITE_CODE_ALPHABET)
            for _ in range(INVITE_CODE_GROUP_LENGTH)
        )
        for _ in range(INVITE_CODE_GROUPS)
    )
    return "WI-" + "-".join(groups)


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


class _GenerateInviteIn(BaseModel):
    note: Optional[str] = Field(default=None, max_length=128)
    expires_in: Optional[str] = Field(default=None, alias="expiresIn")

    model_config = {"populate_by_name": True}


def create_invites_router(cfg: InvitesConfig, *, prefix: str = "/invites") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["invites"])
    Invite = cfg.invite_model
    User = cfg.user_model
    response_model = cfg.response_model or InviteOut
    default_ttl = _configured_expiry("default_expires_in", cfg.default_expires_in)
    max_ttl: Optional[timedelta] = None
    too_long = ""
    if cfg.max_expires_in is not None:
        max_ttl = _configured_expiry("max_expires_in", cfg.max_expires_in)
        if max_ttl is None:
            raise ValueError(
                "InvitesConfig.max_expires_in='never' is not a limit; use None "
                "for no limit"
            )
        if default_ttl is None or default_ttl > max_ttl:
            raise ValueError(
                f"InvitesConfig.default_expires_in={cfg.default_expires_in!r} is "
                f"longer than max_expires_in={cfg.max_expires_in!r}"
            )
        too_long = f"Invites can last at most {_lifetime_label(cfg.max_expires_in)}"
    if default_ttl is not None and not hasattr(Invite, "expires_at"):
        raise ValueError(
            f"InvitesConfig.default_expires_in={cfg.default_expires_in!r} needs "
            f"an expires_at column on {Invite.__name__}; add one, or set "
            "default_expires_in='never' and max_expires_in=None to keep invites "
            "that never expire"
        )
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

    async def _to_dict(db: AsyncSession, inv: Any) -> dict:
        redeemed_as: Optional[str] = None
        if inv.used_by_user_id is not None:
            u = (await db.execute(select(User).where(User.id == inv.used_by_user_id))).scalar_one_or_none()
            if u is not None:
                redeemed_as = u.username
        return {
            "code":         inv.code,
            "note":         getattr(inv, "note", None) or "",
            "status":       _status(inv),
            "created":      inv.created_at.isoformat() if inv.created_at else None,
            "expires":      inv.expires_at.isoformat() if getattr(inv, "expires_at", None) else None,
            "redeemed_at":  inv.used_at.isoformat() if inv.used_at else None,
            "redeemed_as":  redeemed_as,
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

    @router.post("", response_model=response_model)
    async def create_invite(
        payload: _GenerateInviteIn,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        if payload.expires_in in (None, ""):
            ttl = default_ttl
        else:
            ttl = parse_expires_in(payload.expires_in)
        if max_ttl is not None and (ttl is None or ttl > max_ttl):
            raise HTTPException(400, too_long)
        expires_at: Optional[datetime] = None
        if ttl is not None:
            if not hasattr(Invite, "expires_at"):
                raise HTTPException(
                    400, "Invites on this server cannot expire; use never"
                )
            expires_at = expires_at_after(ttl, payload.expires_in)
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
        kwargs: dict[str, Any] = {
            "code": _generate_code(),
            "created_by_user_id": user.id,
        }
        if hasattr(Invite, "note") and payload.note:
            kwargs["note"] = payload.note.strip()
        if expires_at is not None:
            kwargs["expires_at"] = expires_at
        inv = Invite(**kwargs)
        db.add(inv)
        await db.commit()
        await db.refresh(inv)
        return await _to_dict(db, inv)

    declare_dependency_error_responses(
        create_invite,
        _LIFETIME_REFUSED,
        *((_UNUSED_INVITE_CAP_REACHED,) if cap is not None else ()),
    )

    @router.delete("/{code}", response_model=OperationOkOut)
    async def revoke_invite(
        code: str,
        user: Any = Depends(cfg.get_current_user),
        db: AsyncSession = Depends(cfg.get_db),
    ) -> dict:
        conditions = [Invite.code == code, Invite.used_at.is_(None)]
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
            row = (
                await db.execute(select(Invite).where(Invite.code == code))
            ).scalar_one_or_none()
            # Another user's code answers exactly as a missing one: a 403
            # would confirm that a guessed code exists.
            if row is None or (row.created_by_user_id != user.id and not is_admin):
                raise HTTPException(404, "Invite not found")
            if row.used_at is not None:
                raise HTTPException(400, "Invite already redeemed")
            raise HTTPException(400, "Invite already revoked")
        await db.commit()
        return {"ok": True}

    declare_dependency_error_responses(
        revoke_invite, _INVITE_NOT_FOUND, _INVITE_ALREADY_CLOSED
    )
    return router
