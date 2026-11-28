"""Transport-neutral database error classification.

This module deliberately depends only on SQLAlchemy.  Application and domain
code may classify expected database conflicts without importing the kit's
FastAPI-backed persistence adapters.
"""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError, IntegrityError

# query_canceled: the statement ran past ``statement_timeout`` (a write
# queued behind another one's lock, usually). lock_not_available: it waited
# past ``lock_timeout`` or asked for ``NOWAIT``. deadlock_detected and
# serialization_failure: PostgreSQL rolled the transaction back so another
# could finish.
_BUSY_SQLSTATES = frozenset({"57014", "55P03", "40P01", "40001"})


def _sqlstate(error: DBAPIError) -> str | None:
    original = error.orig
    return getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)


def is_unique_violation(error: IntegrityError) -> bool:
    """Recognize common PostgreSQL, SQLite and MySQL duplicate violations."""

    original = error.orig
    if _sqlstate(error) == "23505":
        return True
    args = getattr(original, "args", ())
    if args and args[0] == 1062:  # MySQL duplicate entry
        return True
    message = str(original).lower()
    return (
        "unique constraint" in message
        or "duplicate entry" in message
        or "duplicate key value violates unique" in message
    )


def is_database_busy(error: DBAPIError) -> bool:
    """Recognize a statement PostgreSQL cut off or rolled back so that a retry
    can succeed.

    True for SQLSTATE 57014 (``query_canceled``, which is what
    ``statement_timeout`` raises), 55P03 (``lock_not_available``, from
    ``lock_timeout`` or ``NOWAIT``), 40P01 (``deadlock_detected``: PostgreSQL
    rolled this transaction back to let another one through) and 40001
    (``serialization_failure``). The same request is likely to succeed a
    moment later, once the transaction in its way has finished.
    """

    return _sqlstate(error) in _BUSY_SQLSTATES


__all__ = ["is_database_busy", "is_unique_violation"]
