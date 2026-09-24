"""The '<n>d' / '<n>y' / 'never' lifetimes that invites and API tokens accept."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException

LIFETIME_RE = re.compile(r"^(\d+)([dy])$")


def lifetime_duration(value: str | None) -> Optional[timedelta]:
    """Parse a lifetime, raising ValueError for anything but N d, N y or never.

    N must be positive: a zero lifetime would mint a credential that is
    already expired.
    """
    if value in (None, "", "never"):
        return None
    m = LIFETIME_RE.match(value)
    if not m:
        raise ValueError(value)
    n, unit = int(m.group(1)), m.group(2)
    if n == 0:
        raise ValueError(value)
    try:
        return timedelta(days=n * (365 if unit == "y" else 1))
    except OverflowError:
        raise ValueError(value) from None


def parse_expires_in(value: str | None) -> Optional[timedelta]:
    """Parse '1d' / '7d' / '30d' / '1y' / 'never' / None → timedelta or None."""
    try:
        return lifetime_duration(value)
    except ValueError:
        raise HTTPException(400, f"Invalid expires_in: {value}") from None


def expires_at_after(ttl: timedelta, value: str | None) -> datetime:
    """Now plus `ttl`, or 400 for `value` when that is past datetime's range."""
    try:
        return datetime.now(timezone.utc) + ttl
    except OverflowError:
        raise HTTPException(400, f"Invalid expires_in: {value}") from None
