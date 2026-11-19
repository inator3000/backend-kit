"""Whether an account may act: one answer for every place that admits a user."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, update

ACCOUNT_DISABLED = "account_disabled"


def hash_reset_code(code: str) -> str:
    """What the user row stores for a password-reset code: its SHA-256."""

    return hashlib.sha256(code.strip().encode()).hexdigest()


def is_account_disabled(user: Any) -> bool:
    """True when the user has a ``disabled_at`` (``AdminUserFieldsMixin``)."""

    return getattr(user, "disabled_at", None) is not None


async def revoke_user_sessions(db: Any, session_model: type | None, user_id: Any) -> None:
    """Revoke every live browser session of the user (no commit).

    Each access token names its session, so they all stop on their next
    request too.
    """

    if session_model is None:
        return
    now = datetime.now(timezone.utc)
    await db.execute(
        update(session_model)
        .where(session_model.user_id == user_id, session_model.revoked_at.is_(None))
        .values(revoked_at=now, updated_at=now)
    )


async def delete_user_api_tokens(db: Any, token_model: type | None, user_id: Any) -> None:
    """Delete every API token of the user (no commit)."""

    if token_model is None:
        return
    await db.execute(delete(token_model).where(token_model.user_id == user_id))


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
