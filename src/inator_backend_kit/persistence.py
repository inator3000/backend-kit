"""Small ownership, conflict and lifecycle helpers for application services."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model


async def owned_row_or_404(
    db: AsyncSession,
    model: type,
    row_id: Any,
    owner_id: Any,
    *,
    id_column: ColumnElement[Any] | None = None,
    owner_column: ColumnElement[Any] | None = None,
    id_parser: EntityIdParser | None = None,
    detail: str | None = None,
    options: tuple[Any, ...] = (),
    for_update: bool = False,
) -> Any:
    """Load a row by ID and owner in one query or return an indistinct 404.

    Combining both predicates avoids leaking whether another user owns the ID.
    The identifier is parsed against the model unless an explicit parser is
    supplied for a custom ID type.

    Deprecated for domain data.  New code should use
    :func:`workspace_owned_row_or_404`; this generic helper remains for legacy
    integer ``user_id`` tables and explicit custom owner columns.
    """
    parse_id = entity_id_parser_for_model(model, id_parser)
    try:
        parsed_id = parse_id(row_id)
    except (InvalidEntityId, ValueError, TypeError):
        raise HTTPException(
            status_code=404, detail=detail or f"{model.__name__} not found"
        )

    id_expression = id_column if id_column is not None else model.id
    owner_expression = owner_column if owner_column is not None else model.user_id
    statement = select(model).where(
        id_expression == parsed_id,
        owner_expression == owner_id,
    )
    if options:
        statement = statement.options(*options)
    if for_update:
        # Limit the lock to the requested entity. Eager-loaded nullable
        # relationships may add outer joins that PostgreSQL cannot lock.
        statement = statement.with_for_update(of=model)
    row = (await db.execute(statement)).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=404, detail=detail or f"{model.__name__} not found"
        )
    return row


async def workspace_owned_row_or_404(
    db: AsyncSession,
    model: type,
    row_id: Any,
    workspace_id: Any,
    *,
    id_column: ColumnElement[Any] | None = None,
    workspace_column: ColumnElement[Any] | None = None,
    id_parser: EntityIdParser | None = None,
    detail: str | None = None,
    options: tuple[Any, ...] = (),
    for_update: bool = False,
) -> Any:
    """Load a row by ID and workspace in one indistinct-404 query."""

    return await owned_row_or_404(
        db,
        model,
        row_id,
        workspace_id,
        id_column=id_column,
        owner_column=(
            workspace_column
            if workspace_column is not None
            else model.workspace_id
        ),
        id_parser=id_parser,
        detail=detail,
        options=options,
        for_update=for_update,
    )


def stamp_created(row: Any, actor_id: Any) -> Any:
    """Stamp the creator and initial latest updater on a new domain row."""

    for field in ("created_by_id", "updated_by_id"):
        if not hasattr(row, field):
            raise AttributeError(f"{type(row).__name__} has no actor field {field!r}")
        setattr(row, field, actor_id)
    return row


def stamp_updated(row: Any, actor_id: Any) -> Any:
    """Stamp the actor responsible for the latest mutation."""

    if not hasattr(row, "updated_by_id"):
        raise AttributeError(
            f"{type(row).__name__} has no actor field 'updated_by_id'"
        )
    row.updated_by_id = actor_id
    return row


def is_unique_violation(error: IntegrityError) -> bool:
    """Recognize common PostgreSQL, SQLite and MySQL duplicate violations."""
    original = error.orig
    sqlstate = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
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


async def flush_or_409(
    db: AsyncSession,
    *,
    detail: str = "A record with these values already exists",
) -> None:
    """Flush a known unique write and translate only duplicates to HTTP 409."""
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_violation(exc):
            raise HTTPException(status_code=409, detail=detail) from exc
        raise


async def commit_or_409(
    db: AsyncSession,
    *,
    detail: str = "A record with these values already exists",
) -> None:
    """Commit a known unique write and translate only duplicates to HTTP 409."""
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_unique_violation(exc):
            raise HTTPException(status_code=409, detail=detail) from exc
        raise


def ensure_active(
    row: Any,
    *,
    field: str = "deleted_at",
    detail: str = "Record is already archived",
) -> Any:
    if not hasattr(row, field):
        raise AttributeError(f"{type(row).__name__} has no lifecycle field {field!r}")
    if getattr(row, field, None) is not None:
        raise HTTPException(status_code=409, detail=detail)
    return row


def ensure_archived(
    row: Any,
    *,
    field: str = "deleted_at",
    detail: str = "Record must be archived first",
) -> Any:
    if not hasattr(row, field):
        raise AttributeError(f"{type(row).__name__} has no lifecycle field {field!r}")
    if getattr(row, field, None) is None:
        raise HTTPException(status_code=409, detail=detail)
    return row


def archive_row(
    row: Any,
    *,
    field: str = "deleted_at",
    at: datetime | None = None,
    actor_id: Any | None = None,
    detail: str = "Record is already archived",
) -> Any:
    """Set a model's archive/soft-delete timestamp after guarding its state."""
    ensure_active(row, field=field, detail=detail)
    archived_at = at or datetime.now(timezone.utc)
    if archived_at.tzinfo is None or archived_at.utcoffset() is None:
        raise ValueError("Archive timestamps must include a timezone")
    setattr(row, field, archived_at)
    if hasattr(row, "deleted_by_id"):
        row.deleted_by_id = actor_id
    if actor_id is not None and hasattr(row, "updated_by_id"):
        row.updated_by_id = actor_id
    return row


def restore_row(
    row: Any,
    *,
    field: str = "deleted_at",
    actor_id: Any | None = None,
    detail: str = "Record is not archived",
) -> Any:
    """Clear a model's archive/soft-delete timestamp after guarding its state."""
    if not hasattr(row, field):
        raise AttributeError(f"{type(row).__name__} has no lifecycle field {field!r}")
    if getattr(row, field, None) is None:
        raise HTTPException(status_code=409, detail=detail)
    setattr(row, field, None)
    if hasattr(row, "deleted_by_id"):
        row.deleted_by_id = None
    if actor_id is not None and hasattr(row, "updated_by_id"):
        row.updated_by_id = actor_id
    return row


def ensure_unreferenced(
    reference_count: int,
    *,
    detail: str = "Record is still referenced and cannot be deleted",
) -> None:
    """Guard a hard delete when the caller has already counted references."""
    if type(reference_count) is not int or reference_count < 0:
        raise ValueError("reference_count must be a non-negative integer")
    if reference_count:
        raise HTTPException(status_code=409, detail=detail)
