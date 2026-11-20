from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated
from zoneinfo import ZoneInfo, reset_tzpath

import pytest
from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, TypeAdapter, ValidationError

from inator_backend_kit import IanaTimezoneName
from inator_backend_kit.datetimes import (
    BoundedAwareDatetime,
    BoundedDate,
    BoundedDatetime,
    InvalidTimezoneError,
    as_utc,
    canonical_timezone_name,
    iana_timezone,
    is_expired,
    local_day_utc_bounds,
    local_month_utc_bounds,
    local_year_utc_bounds,
)
from inator_backend_kit.http_errors import request_validation_error_handler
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
        # Longer than a file name may be: the lookup raises OSError.
        "Europe/" + "x" * 300,
        "x" * 300,
    ):
        with pytest.raises(InvalidTimezoneError):
            canonical_timezone_name(invalid)
        with pytest.raises(InvalidTimezoneError):
            iana_timezone(invalid)

    with pytest.raises(InvalidTimezoneError):
        canonical_timezone_name(None)  # type: ignore[arg-type]


def test_packaged_tzdata_resolves_zones_without_a_system_database() -> None:
    reset_tzpath(())
    ZoneInfo.clear_cache()
    try:
        assert canonical_timezone_name("America/Ciudad_Juarez") == (
            "America/Ciudad_Juarez"
        )
        assert iana_timezone("Europe/Kiev").key == "Europe/Kyiv"
    finally:
        reset_tzpath()
        ZoneInfo.clear_cache()


def test_iana_timezone_name_is_a_reusable_fastapi_contract() -> None:
    class Payload(BaseModel):
        timezone: IanaTimezoneName

    assert Payload(timezone="Europe/Kiev").timezone == "Europe/Kyiv"
    with pytest.raises(ValidationError, match="unknown IANA timezone"):
        Payload(timezone="Mars/Olympus_Mons")
    # Within the type's 255 characters but over a file name's 255 bytes: the
    # zone lookup's OSError used to escape the validator (a 500).
    for long_name in ("é" * 200, "Europe/" + "é" * 200):
        with pytest.raises(ValidationError, match="unknown IANA timezone"):
            TypeAdapter(IanaTimezoneName).validate_python(long_name)

    app = FastAPI()

    @app.get("/calendar")
    async def calendar(
        timezone_name: Annotated[IanaTimezoneName, Query(alias="time_zone")] = "UTC",
    ) -> dict[str, str]:
        return {"timezone": timezone_name}

    client = TestClient(app)
    response = client.get("/calendar", params={"time_zone": "Europe/Kiev"})
    assert response.status_code == 200
    assert response.json() == {"timezone": "Europe/Kyiv"}

    response = client.get("/calendar", params={"time_zone": "Mars/Olympus_Mons"})
    assert response.status_code == 422


def test_a_refused_request_timezone_is_not_repeated_in_the_422() -> None:
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)

    @app.get("/calendar")
    async def calendar(time_zone: IanaTimezoneName = "UTC") -> dict[str, str]:
        return {"timezone": time_zone}

    pasted = "s3cr3t-token-pasted-into-the-wrong-field"
    for sent in (pasted, f"Etc/{pasted}", f" {pasted} "):
        response = TestClient(app).get("/calendar", params={"time_zone": sent})

        assert response.status_code == 422
        assert "s3cr3t" not in response.text
        assert response.json()["detail"][0]["loc"] == ["query", "time_zone"]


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


def test_year_one_east_of_utc_is_a_value_error_not_an_overflow() -> None:
    # Local midnight of 0001-01-01 in Tokyo or Kyiv is in year 0 in UTC.
    with pytest.raises(ValueError, match="range a UTC datetime can hold"):
        local_month_utc_bounds(1, 1, "Asia/Tokyo")
    with pytest.raises(ValueError, match="range a UTC datetime can hold"):
        local_year_utc_bounds(1, "Europe/Kyiv")
    with pytest.raises(ValueError, match="range a UTC datetime can hold"):
        local_day_utc_bounds(date(1, 1, 1), "Asia/Tokyo")
    # West of UTC the same year has its bounds.
    start, _end = local_year_utc_bounds(1, "America/New_York")
    assert start.year == 1


class _WatchIn(BaseModel):
    watched_at: BoundedDatetime | None = None
    watched_on: BoundedDate | None = None
    recorded_at: BoundedAwareDatetime | None = None


def _bounded_app() -> FastAPI:
    app = FastAPI()

    @app.post("/watches")
    def create_watch(payload: _WatchIn) -> dict[str, str | None]:
        local_day = None
        if payload.watched_at is not None:
            as_utc(payload.watched_at)
            payload.watched_at.astimezone(ZoneInfo("Pacific/Kiritimati"))
            payload.watched_at.astimezone(ZoneInfo("Etc/GMT+12"))
        if payload.watched_on is not None:
            for zone in ("Pacific/Kiritimati", "Etc/GMT+12"):
                local_day_utc_bounds(payload.watched_on, zone)
            local_day = payload.watched_on.isoformat()
        return {"day": local_day}

    return app


@pytest.mark.parametrize(
    "payload",
    [
        # The movieinator B-P2-4 repro: both ended in OverflowError → 500.
        {"watched_at": "0001-01-01T00:00:00+01:00"},
        {"watched_at": "9999-12-31T23:00:00-05:00"},
        {"watched_at": "0001-01-01T12:00:00"},
        {"watched_at": "9999-12-31T00:00:00Z"},
        {"watched_on": "0001-01-01"},
        {"watched_on": "9999-12-31"},
        {"recorded_at": "0001-01-01T00:00:00+01:00"},
    ],
)
def test_out_of_range_user_dates_are_a_422(payload: dict[str, str]) -> None:
    client = TestClient(_bounded_app(), raise_server_exceptions=False)

    response = client.post("/watches", json=payload)

    assert response.status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        {"watched_at": "0001-01-02T00:00:00Z"},
        {"watched_at": "0001-01-02T00:00:00"},
        {"watched_at": "9999-12-30T23:59:59.999999Z"},
        {"watched_at": "9999-12-31T09:00:00+14:00"},
        {"watched_at": "2026-09-29T12:00:00+03:00"},
        {"watched_on": "0001-01-02"},
        {"watched_on": "9999-12-30"},
        {"recorded_at": "2026-09-29T12:00:00+03:00"},
    ],
)
def test_bounded_dates_convert_to_any_offset(payload: dict[str, str]) -> None:
    client = TestClient(_bounded_app())

    response = client.post("/watches", json=payload)

    assert response.status_code == 200


def test_bounded_aware_datetime_requires_an_offset() -> None:
    client = TestClient(_bounded_app())

    response = client.post("/watches", json={"recorded_at": "2026-09-29T12:00:00"})

    assert response.status_code == 422


def test_bounded_types_document_like_plain_dates() -> None:
    # Adopting the types must not change an application's OpenAPI contract.
    assert TypeAdapter(BoundedDatetime).json_schema() == TypeAdapter(
        datetime
    ).json_schema()
    assert TypeAdapter(BoundedDate).json_schema() == TypeAdapter(date).json_schema()


@pytest.mark.parametrize(
    "name",
    ["localtime", "posixrules", "Factory", "posix/Europe/Kyiv", "right/UTC"],
)
def test_host_and_placeholder_zone_files_are_not_timezones(name: str) -> None:
    # ``localtime`` and ``posixrules`` load through zoneinfo on a typical
    # host, and PostgreSQL on its own tzdata rejects localtime:
    # ?time_zone=localtime was a 500 (movieinator B-P2-1).
    with pytest.raises(InvalidTimezoneError):
        canonical_timezone_name(name)


def test_known_names_narrow_to_what_the_database_knows() -> None:
    database = frozenset({"UTC", "Europe/Kyiv"})

    assert canonical_timezone_name("Europe/Kiev", known_names=database) == (
        "Europe/Kyiv"
    )
    with pytest.raises(InvalidTimezoneError):
        canonical_timezone_name("America/Coyhaique", known_names=database)


def test_posix_and_right_trees_are_refused_where_the_host_ships_them(
    tmp_path: Path,
) -> None:
    # Some hosts install duplicate posix/ and right/ trees next to the zones;
    # zoneinfo loads them there. PostgreSQL never knows right/, and a build on
    # the system tzdata knows posix/ where the system installs it.
    kyiv = (resources.files("tzdata") / "zoneinfo" / "Europe" / "Kyiv").read_bytes()
    utc = (resources.files("tzdata") / "zoneinfo" / "UTC").read_bytes()
    (tmp_path / "posix" / "Europe").mkdir(parents=True)
    (tmp_path / "right").mkdir()
    (tmp_path / "posix" / "Europe" / "Kyiv").write_bytes(kyiv)
    (tmp_path / "right" / "UTC").write_bytes(utc)
    reset_tzpath((str(tmp_path),))
    ZoneInfo.clear_cache()
    try:
        for name in ("posix/Europe/Kyiv", "right/UTC"):
            assert ZoneInfo(name).key == name
            with pytest.raises(InvalidTimezoneError):
                canonical_timezone_name(name)
    finally:
        reset_tzpath()
        ZoneInfo.clear_cache()


def test_a_zone_lookup_that_fails_for_another_reason_stays_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only a name too long for a file name is an unknown zone; a lookup the
    # server cannot do (EACCES, EMFILE, EIO) is the server's failure, not
    # the client's bad input.
    import errno

    from inator_backend_kit import datetimes

    def unreadable(_name: str) -> ZoneInfo:
        raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(datetimes, "ZoneInfo", unreadable)

    with pytest.raises(OSError) as raised:
        canonical_timezone_name("Europe/Kyiv")
    assert not isinstance(raised.value, InvalidTimezoneError)
    assert raised.value.errno == errno.EACCES
