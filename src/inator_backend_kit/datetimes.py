"""Timezone normalization and DST-safe local calendar boundaries."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, StringConstraints


IANA_TIMEZONE_ALIASES = {
    # Renamed by IANA in 2022. Browsers and persisted preferences may still
    # send the backwards link, while minimal tzdata images may omit it.
    "Europe/Kiev": "Europe/Kyiv",
}

TimezoneLike = str | ZoneInfo


class InvalidTimezoneError(ValueError):
    """Raised when a value is not a strict, supported IANA timezone name."""


def canonical_timezone_name(value: str) -> str:
    """Return a validated canonical IANA name.

    Whitespace is rejected instead of stripped so invalid persisted values do
    not silently acquire a different meaning at an API boundary.
    """

    if not isinstance(value, str):
        raise InvalidTimezoneError("timezone must be an IANA timezone name")
    if not value or value != value.strip():
        raise InvalidTimezoneError(
            "timezone must be a non-empty IANA timezone name without whitespace"
        )
    canonical = IANA_TIMEZONE_ALIASES.get(value, value)
    try:
        ZoneInfo(canonical)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise InvalidTimezoneError(f"unknown IANA timezone: {value!r}") from exc
    return canonical


IanaTimezoneName = Annotated[
    str,
    StringConstraints(min_length=1, max_length=255),
    AfterValidator(canonical_timezone_name),
]
"""Pydantic/FastAPI type for a canonical, resolvable IANA timezone name."""


def iana_timezone(value: TimezoneLike) -> ZoneInfo:
    """Resolve a timezone name or revalidate a :class:`ZoneInfo` instance."""

    if isinstance(value, ZoneInfo):
        if value.key is None:
            raise InvalidTimezoneError("ZoneInfo must have an IANA timezone key")
        value = value.key
    return ZoneInfo(canonical_timezone_name(value))


def _local_midnight_utc(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=zone).astimezone(timezone.utc)


def local_day_utc_bounds(
    day: date,
    timezone_name: TimezoneLike,
) -> tuple[datetime, datetime]:
    """Return the half-open UTC range covering one local calendar day."""

    if type(day) is not date:
        raise TypeError("day must be a date")
    zone = iana_timezone(timezone_name)
    try:
        next_day = day + timedelta(days=1)
    except OverflowError as exc:
        raise ValueError("day must have a representable following day") from exc
    return _local_midnight_utc(day, zone), _local_midnight_utc(next_day, zone)


def local_month_utc_bounds(
    year: int,
    month: int,
    timezone_name: TimezoneLike,
) -> tuple[datetime, datetime]:
    """Return the half-open UTC range covering one local calendar month."""

    if type(year) is not int or not 1 <= year <= 9998:
        raise ValueError("year must be between 1 and 9998")
    if type(month) is not int or not 1 <= month <= 12:
        raise ValueError("month must be between 1 and 12")
    start_day = date(year, month, 1)
    next_day = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    zone = iana_timezone(timezone_name)
    return _local_midnight_utc(start_day, zone), _local_midnight_utc(next_day, zone)


def local_year_utc_bounds(
    year: int,
    timezone_name: TimezoneLike,
) -> tuple[datetime, datetime]:
    """Return the half-open UTC range covering one local calendar year."""

    if type(year) is not int or not 1 <= year <= 9998:
        raise ValueError("year must be between 1 and 9998")
    zone = iana_timezone(timezone_name)
    return (
        _local_midnight_utc(date(year, 1, 1), zone),
        _local_midnight_utc(date(year + 1, 1, 1), zone),
    )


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
