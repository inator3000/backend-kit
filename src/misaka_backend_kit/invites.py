"""Bootstrap helper — generate a single open invite on first run.

Call once during app startup. If the invite table is empty, generates a
random code, inserts it, and prints it to stdout so the operator can see
it in the container logs.
"""
from __future__ import annotations

import secrets
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


async def ensure_first_invite(
    db: AsyncSession,
    invite_model: type,
    *,
    log_prefix: str = "[backend-kit]",
) -> str | None:
    """Insert a random invite if none exist. Returns the code, or None
    if invites were already present."""
    existing = (await db.execute(select(invite_model).limit(1))).scalar_one_or_none()
    if existing is not None:
        return None
    code = secrets.token_urlsafe(16)
    db.add(invite_model(code=code))
    await db.commit()
    print(f"\n{log_prefix} Bootstrap invite generated:\n    {code}\n", flush=True)
    return code
