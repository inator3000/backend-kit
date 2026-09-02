"""Transport-neutral SQLAlchemy ownership and conflict primitives."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement

from .database_errors import is_unique_violation
from .ids import EntityIdParser, InvalidEntityId, entity_id_parser_for_model


ErrorFactory = Callable[[str], BaseException]
FlushOperation = Callable[[], Awaitable[None]]


def _raise(factory: ErrorFactory, detail: str) -> NoReturn:
    raise factory(detail)


async def owned_row_or_error(
    db: AsyncSession,
    model: type,
    row_id: Any,
    owner_id: Any,
    *,
    error_factory: ErrorFactory,
    id_column: ColumnElement[Any] | None = None,
    owner_column: ColumnElement[Any] | None = None,
    id_parser: EntityIdParser | None = None,
    detail: str | None = None,
    options: tuple[Any, ...] = (),
    for_update: bool = False,
) -> Any:
    """Load an owner-scoped row without coupling the application to HTTP."""

    message = detail or f"{model.__name__} not found"
    parse_id = entity_id_parser_for_model(model, id_parser)
    try:
        parsed_id = parse_id(row_id)
    except (InvalidEntityId, ValueError, TypeError):
        _raise(error_factory, message)

    id_expression = id_column if id_column is not None else model.id
    owner_expression = owner_column if owner_column is not None else model.user_id
    statement = select(model).where(
        id_expression == parsed_id,
        owner_expression == owner_id,
    )
    if options:
        statement = statement.options(*options)
    if for_update:
        statement = statement.with_for_update(of=model)
    row = (await db.execute(statement)).scalar_one_or_none()
    if row is None:
        _raise(error_factory, message)
    return row


async def workspace_owned_row_or_error(
    db: AsyncSession,
    model: type,
    row_id: Any,
    workspace_id: Any,
    *,
    error_factory: ErrorFactory,
    id_column: ColumnElement[Any] | None = None,
    workspace_column: ColumnElement[Any] | None = None,
    id_parser: EntityIdParser | None = None,
    detail: str | None = None,
    options: tuple[Any, ...] = (),
    for_update: bool = False,
) -> Any:
    """Load a workspace-scoped row with indistinct invalid/missing errors."""

    return await owned_row_or_error(
        db,
        model,
        row_id,
        workspace_id,
        error_factory=error_factory,
        id_column=id_column,
        owner_column=(
            workspace_column if workspace_column is not None else model.workspace_id
        ),
        id_parser=id_parser,
        detail=detail,
        options=options,
        for_update=for_update,
    )


async def flush_unique_or_error(
    db: AsyncSession,
    *,
    error_factory: ErrorFactory,
    detail: str,
    operation: FlushOperation | None = None,
    rollback: bool = False,
) -> None:
    """Translate only a unique violation and preserve all other DB failures."""

    try:
        await (operation or db.flush)()
    except IntegrityError as error:
        if rollback:
            await db.rollback()
        if is_unique_violation(error):
            raise error_factory(detail) from error
        raise


__all__ = [
    "ErrorFactory",
    "FlushOperation",
    "flush_unique_or_error",
    "owned_row_or_error",
    "workspace_owned_row_or_error",
]
