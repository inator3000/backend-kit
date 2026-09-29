"""Timezone normalization and DST-safe local calendar boundaries."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, AwareDatetime, StringConstraints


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


# One day inside ``datetime``'s range on each side. UTC offsets are below
# 24 hours, so an instant inside these bounds converts to any timezone, and
# the local midnights of a day inside the date bounds (and of the day after)
# convert to UTC, without an ``OverflowError``.
BOUNDED_DATE_MIN = date(1, 1, 2)
BOUNDED_DATE_MAX = date(9999, 12, 30)
BOUNDED_DATETIME_MIN = datetime.combine(BOUNDED_DATE_MIN, time.min, tzinfo=timezone.utc)
BOUNDED_DATETIME_MAX = datetime.combine(BOUNDED_DATE_MAX, time.max, tzinfo=timezone.utc)


def require_bounded_datetime(value: datetime) -> datetime:
    """Return ``value`` unchanged if its UTC instant is inside the bounds.

    A naive value counts as UTC, as in :func:`as_utc`. Anything else raises
    ``ValueError``, which Pydantic reports as a 422 instead of letting a
    later ``as_utc`` or local-date conversion fail with ``OverflowError``.
    """

    if not isinstance(value, datetime):
        raise TypeError("value must be a datetime")
    try:
        instant = as_utc(value)
    except OverflowError:
        instant = None
    if instant is None or not BOUNDED_DATETIME_MIN <= instant <= BOUNDED_DATETIME_MAX:
        raise ValueError(
            f"datetime must be between {BOUNDED_DATE_MIN.isoformat()} and "
            f"{BOUNDED_DATE_MAX.isoformat()} UTC"
        )
    return value


def require_bounded_date(value: date) -> date:
    """Return ``value`` unchanged if it is inside the date bounds."""

    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError("value must be a date")
    if not BOUNDED_DATE_MIN <= value <= BOUNDED_DATE_MAX:
        raise ValueError(
            f"date must be between {BOUNDED_DATE_MIN.isoformat()} and "
            f"{BOUNDED_DATE_MAX.isoformat()}"
        )
    return value


BoundedDatetime = Annotated[datetime, AfterValidator(require_bounded_datetime)]
"""A user-supplied datetime (naive means UTC) that converts without overflow."""

BoundedAwareDatetime = Annotated[
    AwareDatetime, AfterValidator(require_bounded_datetime)
]
"""Like :data:`BoundedDatetime`, but the value must carry a UTC offset."""

BoundedDate = Annotated[date, AfterValidator(require_bounded_date)]
"""A user-supplied calendar day whose local-day bounds convert without overflow."""


def is_expired(value: datetime | None, *, now: datetime | None = None) -> bool:
    if value is None:
        return False
    reference = as_utc(now or datetime.now(timezone.utc))
    return as_utc(value) <= reference
