"""Transport-neutral database error classification.

This module deliberately depends only on SQLAlchemy.  Application and domain
code may classify expected database conflicts without importing the kit's
FastAPI-backed persistence adapters.
"""

from __future__ import annotations

from sqlalchemy.exc import IntegrityError


def is_unique_violation(error: IntegrityError) -> bool:
    """Recognize common PostgreSQL, SQLite and MySQL duplicate violations."""

    original = error.orig
    sqlstate = getattr(original, "sqlstate", None) or getattr(
        original,
        "pgcode",
        None,
    )
    if sqlstate == "23505":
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


__all__ = ["is_unique_violation"]
