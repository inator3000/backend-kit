from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from inator_backend_kit.datetimes import as_utc, is_expired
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
