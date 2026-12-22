"""Two people edit one record: the second save is refused, not merged.

A form keeps the ``updated_at`` the record had when it was opened and sends
it back with the save. The command loads the row under a lock, calls
`refuse_if_changed`, applies the change and calls `mark_changed`. When
someone saved in between, the answer is a 409 with the code
``record_changed`` that says who and when, so the page can offer to reload
and keep what was typed::

    person = await owned_row_or_error(..., for_update=True)
    await refuse_if_changed(
        db, person, payload.seen_updated_at, actor_id=actor_id, user_model=User
    )
    ...
    mark_changed(person, actor_id)

Register the code once in the application's error catalog, as a conflict:
``RECORD_CHANGED: application_error_http_spec(ErrorKind.CONFLICT)``. The
``params`` of the answer are

- ``changed_at``: ISO 8601 in UTC, the record's ``updated_at`` now;
- ``changed_by``: that person's name, or null when it is not known;
- ``changed_by_you``: true when the same account saved it, on another device
  or in another tab.

Three things only the application can get right: the row is locked (or the
whole workspace is) before the comparison, or two saves can both pass it; the
client returns ``updated_at`` as it got it, since a JavaScript ``Date`` drops
the microseconds; and `mark_changed` runs for every edit of what the form
shows, rows of other tables included, or such an edit goes unnoticed.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .errors import ConflictError

RECORD_CHANGED = "record_changed"


def _utc(moment: datetime) -> datetime:
    # SQLite hands a stored UTC time back without its zone.
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


class RecordChanged(ConflictError):
    """Someone saved the record after the form was opened."""

    def __init__(
        self,
        changed_at: datetime,
        *,
        changed_by: str | None = None,
        changed_by_you: bool = False,
    ) -> None:
        super().__init__(
            RECORD_CHANGED,
            "The record was changed after it was opened; reload it and save again",
            params={
                "changed_at": _utc(changed_at).isoformat().replace("+00:00", "Z"),
                "changed_by": changed_by,
                "changed_by_you": changed_by_you,
            },
        )


def changed_since(row: Any, seen: datetime | None) -> bool:
    """Whether ``row`` was saved after ``seen``, the ``updated_at`` a form got.

    ``None`` is a client that does not take part, such as a script with an
    API token: never a conflict.
    """

    return seen is not None and _utc(row.updated_at) != _utc(seen)


async def refuse_if_changed(
    db: AsyncSession,
    row: Any,
    seen: datetime | None,
    *,
    actor_id: Any,
    user_model: type | None = None,
    name_of: Callable[[Any], str | None] = lambda user: user.username,
) -> None:
    """Raise `RecordChanged` when ``row`` was saved after ``seen``.

    ``updated_by_id`` (``UUIDv7ActorAuditMixin``) says who; a row without
    the column, or whose person's account is gone, gives no name.
    ``user_model`` is where the name is read, only when there is a conflict.
    """

    if not changed_since(row, seen):
        return
    changer_id = getattr(row, "updated_by_id", None)
    changer = None
    if changer_id is not None and user_model is not None:
        changer = await db.get(user_model, changer_id)
    raise RecordChanged(
        row.updated_at,
        changed_by=None if changer is None else name_of(changer),
        changed_by_you=changer_id is not None and changer_id == actor_id,
    )


def mark_changed(row: Any, actor_id: Any) -> None:
    """Record an edit: who made it, and a later ``updated_at`` than before.

    Needed even when no column of the row itself changes (the form's names or
    participants live in other tables). The time always moves, whatever the
    clock did since the last edit.
    """

    if hasattr(row, "updated_by_id"):
        row.updated_by_id = actor_id
    now = datetime.now(timezone.utc)
    if row.updated_at is not None:
        now = max(now, _utc(row.updated_at) + timedelta(microseconds=1))
    row.updated_at = now


__all__ = [
    "RECORD_CHANGED",
    "RecordChanged",
    "changed_since",
    "mark_changed",
    "refuse_if_changed",
]
