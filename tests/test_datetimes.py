from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from inator_backend_kit.datetimes import (
    InvalidTimezoneError,
    as_utc,
    canonical_timezone_name,
    iana_timezone,
    is_expired,
    local_day_utc_bounds,
    local_month_utc_bounds,
    local_year_utc_bounds,
)
from inator_backend_kit.invites import _status


def test_database_naive_timestamps_are_treated_as_utc() -> None:
    naive = datetime(2026, 7, 17, 12, 0)

    assert as_utc(naive) == datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)
    assert is_expired(
        naive,
        now=datetime(2026, 7, 17, 12, 1, tzinfo=timezone.utc),
    )


def test_invite_status_handles_naive_sqlite_expiry() -> None:
    invite = SimpleNamespace(
        used_at=None,
        revoked_at=None,
        expires_at=datetime.now() - timedelta(seconds=1),
    )

    assert _status(invite) == "expired"


def test_timezone_names_are_strictly_validated_and_canonicalized() -> None:
    assert canonical_timezone_name("Europe/Kiev") == "Europe/Kyiv"
    assert canonical_timezone_name("America/Los_Angeles") == ("America/Los_Angeles")
    assert iana_timezone("Europe/Kiev").key == "Europe/Kyiv"

    for invalid in (
        "",
        " Europe/Kyiv",
        "Europe/Kyiv ",
        "Mars/Olympus_Mons",
    ):
        with pytest.raises(InvalidTimezoneError):
            canonical_timezone_name(invalid)

    with pytest.raises(InvalidTimezoneError):
        canonical_timezone_name(None)  # type: ignore[arg-type]


def test_local_day_bounds_follow_spring_and_fall_dst() -> None:
    spring_start, spring_end = local_day_utc_bounds(
        date(2026, 3, 29),
        "Europe/Kyiv",
    )
    fall_start, fall_end = local_day_utc_bounds(
        date(2026, 10, 25),
        "Europe/Kiev",
    )

    assert spring_start == datetime(2026, 3, 28, 22, tzinfo=timezone.utc)
    assert spring_end == datetime(2026, 3, 29, 21, tzinfo=timezone.utc)
    assert spring_end - spring_start == timedelta(hours=23)
    assert fall_start == datetime(2026, 10, 24, 21, tzinfo=timezone.utc)
    assert fall_end == datetime(2026, 10, 25, 22, tzinfo=timezone.utc)
    assert fall_end - fall_start == timedelta(hours=25)


def test_local_month_and_year_bounds_are_half_open_utc_ranges() -> None:
    month_start, month_end = local_month_utc_bounds(
        2026,
        3,
        "Europe/Kyiv",
    )
    year_start, year_end = local_year_utc_bounds(2026, "Asia/Tokyo")

    assert month_start == datetime(2026, 2, 28, 22, tzinfo=timezone.utc)
    assert month_end == datetime(2026, 3, 31, 21, tzinfo=timezone.utc)
    assert year_start == datetime(2025, 12, 31, 15, tzinfo=timezone.utc)
    assert year_end == datetime(2026, 12, 31, 15, tzinfo=timezone.utc)


def test_local_bounds_reject_invalid_calendar_inputs() -> None:
    with pytest.raises(TypeError, match="date"):
        local_day_utc_bounds(datetime(2026, 1, 1), "UTC")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="month"):
        local_month_utc_bounds(2026, 13, "UTC")
    with pytest.raises(ValueError, match="year"):
        local_month_utc_bounds(9999, 1, "UTC")
    with pytest.raises(ValueError, match="year"):
        local_year_utc_bounds(0, "UTC")
