"""Whether an account may act: one answer for every place that admits a user."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, update

from .audit import INCLUDE_ALL_WORKSPACES_OPTION

ACCOUNT_DISABLED = "account_disabled"


# Starts a reset code whose use also ends the account's API tokens. It is part
# of the code, and so of the stored hash: without it the code is another one.
# ``token_urlsafe`` never writes a dot, so no other code can start like this.
_REVOKES_API_TOKENS = "t."


def new_reset_code(*, revoke_api_tokens: bool = False) -> str:
    """A password-reset code; it carries whether its use ends the API tokens."""

    code = secrets.token_urlsafe(24)
    return _REVOKES_API_TOKENS + code if revoke_api_tokens else code


def reset_code_revokes_api_tokens(code: str) -> bool:
    """Whether the admin asked for that when issuing ``code``."""

    return code.strip().startswith(_REVOKES_API_TOKENS)


def hash_reset_code(code: str) -> str:
    """What the user row stores for a password-reset code: its SHA-256."""

    return hashlib.sha256(code.strip().encode()).hexdigest()


def is_account_disabled(user: Any) -> bool:
    """True when the user has a ``disabled_at`` (``AdminUserFieldsMixin``)."""

    return getattr(user, "disabled_at", None) is not None


async def revoke_user_sessions(db: Any, session_model: type | None, user_id: Any) -> None:
    """Revoke every live browser session of the user (no commit).

    Each access token names its session, so they all stop on their next
    request too. ``updated_at`` keeps the session's last activity: the admin
    list reads "last seen" from it, and an admin's disable or a reset by code
    is not the account using the session.
    """

    if session_model is None:
        return
    now = datetime.now(timezone.utc)
    await db.execute(
        update(session_model)
        .where(session_model.user_id == user_id, session_model.revoked_at.is_(None))
        # Set to itself, or the column's onupdate would stamp it now.
        .values(revoked_at=now, updated_at=session_model.updated_at)
    )


async def delete_user_api_tokens(db: Any, token_model: type | None, user_id: Any) -> None:
    """Delete every API token of the user, in every workspace (no commit)."""

    if token_model is None:
        return
    # Every workspace's tokens of the account, whatever workspace the
    # session is bound to; the statement scope is lifted for this statement.
    await db.execute(
        delete(token_model)
        .where(token_model.user_id == user_id)
        .execution_options(
            synchronize_session=False, **{INCLUDE_ALL_WORKSPACES_OPTION: True}
        )
    )


async def revoke_unused_invites(db: Any, invite_model: type | None, user_id: Any) -> None:
    """Revoke every invite the user made that has not registered anyone yet
    (no commit): an invite speaks for the account that made it.

    Soft (``revoked_at``) where the model has it, so the invite list says
    so; deleted otherwise. An invite model without ``created_by_user_id``
    names no maker and is left alone.
    """

    if invite_model is None or not hasattr(invite_model, "created_by_user_id"):
        return
    conditions = [
        invite_model.created_by_user_id == user_id,
        invite_model.used_at.is_(None),
    ]
    if hasattr(invite_model, "revoked_at"):
        conditions.append(invite_model.revoked_at.is_(None))
        await db.execute(
            update(invite_model)
            .where(*conditions)
            .values(revoked_at=func.now())
            .execution_options(synchronize_session=False)
        )
    else:
        await db.execute(
            delete(invite_model)
            .where(*conditions)
            .execution_options(synchronize_session=False)
        )


async def delete_user_push_subscriptions(
    db: Any, subscription_model: type | None, user_id: Any
) -> None:
    """Forget every Web Push subscription of the user (no commit).

    Nothing more is sent to the account's devices; a browser the user signs
    in on again subscribes again (the UI kit re-registers a subscription the
    browser still holds on every signed-in load).
    """

    if subscription_model is None:
        return
    await db.execute(
        delete(subscription_model).where(subscription_model.user_id == user_id)
    )
