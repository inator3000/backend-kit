"""Quiet hours: a daily window on the user's own clock in which nothing but
the in-app list is told anything."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def quiet_until(
    now: datetime, zone: ZoneInfo, quiet_from: time | None, quiet_to: time | None
) -> datetime | None:
    """The UTC instant the window ``now`` falls in ends, or ``None`` when
    ``now`` is outside it (or there is no window).

    ``quiet_from`` is inside the window and ``quiet_to`` is not. A window whose
    start is after its end wraps midnight (22:00–07:00); equal ends are no
    window at all.
    """

    if quiet_from is None or quiet_to is None or quiet_from == quiet_to:
        return None
    local = now.astimezone(zone)
    clock = local.time().replace(tzinfo=None)
    day = local.date()
    if quiet_from < quiet_to:
        if not quiet_from <= clock < quiet_to:
            return None
        end_day = day
    elif clock >= quiet_from:
        end_day = day + timedelta(days=1)
    elif clock < quiet_to:
        end_day = day
    else:
        return None
    return datetime.combine(end_day, quiet_to, tzinfo=zone).astimezone(UTC)


__all__ = ["quiet_until"]
