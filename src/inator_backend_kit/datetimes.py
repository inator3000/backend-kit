"""Timezone normalization shared by database-backed expiry checks."""

from __future__ import annotations

from datetime import datetime, timezone


def as_utc(value: datetime) -> datetime:
    """Treat database-naive values as UTC and normalize aware values to UTC."""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def is_expired(value: datetime | None, *, now: datetime | None = None) -> bool:
    if value is None:
        return False
    reference = as_utc(now or datetime.now(timezone.utc))
    return as_utc(value) <= reference
