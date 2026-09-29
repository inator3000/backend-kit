"""Request audit stamping and workspace ownership guards for SQLAlchemy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from sqlalchemy import event, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import MANYTOONE, Session
from sqlalchemy.orm.attributes import NO_VALUE
from sqlalchemy.orm.exc import UnmappedColumnError


ACTOR_ID_INFO_KEY = "inator_actor_id"
WORKSPACE_ID_INFO_KEY = "inator_workspace_id"

AuditOperation = Literal["new", "dirty", "deleted"]
AllowUnscopedHook = Callable[[Any], bool]
BeforeFlushListener = Callable[[Session, Any, Any], None]


@dataclass(frozen=True, slots=True)
class AuditRowContext:
    """Verified context supplied to app-specific row hooks."""

    session: Session
    actor_id: Any
    workspace_id: Any
    operation: AuditOperation


RowHook = Callable[[Any, AuditRowContext], None]


@dataclass(frozen=True, slots=True)
class WorkspaceAuditConfig:
    """Configure field names and app-specific workspace rules.

    ``allow_unscoped`` supports deliberately global rows whose mapped
    ``workspace_id`` is ``NULL``. ``prepare_row`` may derive ownership from a
    verified parent before the generic guard runs. ``validate_row`` adds
    domain-specific reference checks after the generic ownership invariant.

    ``follow_foreign_keys`` makes the guard read each row's parents: the rows
    its foreign keys and loaded many-to-one relationships point at, pending
    rows in the session first, then the database. A row whose parents sit in
    another workspace than its own is refused on insert and update, even
    where the schema has no composite ``(id, workspace_id)`` foreign key. In a
    session with no bound request context, a new row with no workspace takes
    the one workspace its parents share, and parents in two workspaces are
    refused. ``single_workspace_fallback`` gives such a row the only
    workspace when its parents name none and the table its workspace column
    references holds exactly one row. With either option on, an unbound new
    row that ends up with no workspace is refused unless ``allow_unscoped``
    accepts it. Both default to off.
    """

    actor_info_key: str = ACTOR_ID_INFO_KEY
    workspace_info_key: str = WORKSPACE_ID_INFO_KEY
    workspace_field: str = "workspace_id"
    created_by_field: str = "created_by_id"
    updated_by_field: str = "updated_by_id"
    allow_unscoped: AllowUnscopedHook | None = None
    prepare_row: RowHook | None = None
    validate_row: RowHook | None = None
    follow_foreign_keys: bool = False
    single_workspace_fallback: bool = False


DEFAULT_WORKSPACE_AUDIT_CONFIG = WorkspaceAuditConfig()


def bind_audit_context(
    session: AsyncSession | Session,
    *,
    actor_id: Any,
    workspace_id: Any,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> None:
    """Bind one verified request actor/workspace pair to a DB session."""

    if actor_id is None:
        raise ValueError("actor_id is required")
    if workspace_id is None:
        raise ValueError("workspace_id is required")
    session.info[config.actor_info_key] = actor_id
    session.info[config.workspace_info_key] = workspace_id


def clear_audit_context(
    session: AsyncSession | Session,
    *,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> None:
    """Remove request context before reusing a manually managed session."""

    session.info.pop(config.actor_info_key, None)
    session.info.pop(config.workspace_info_key, None)


def _has_mapped_column(row: Any, field: str) -> bool:
    return inspect(row).mapper.columns.get(field) is not None


def _guard_workspace_immutability(row: Any, config: WorkspaceAuditConfig) -> None:
    state = inspect(row)
    if state.mapper.columns.get(config.workspace_field) is None:
        return
    attribute = state.attrs.get(config.workspace_field)
    if attribute is not None and attribute.history.has_changes():
        raise ValueError("Workspace ownership cannot be changed")


def _guard_workspace_row(
    row: Any,
    *,
    context: AuditRowContext,
    config: WorkspaceAuditConfig,
) -> None:
    if config.prepare_row is not None:
        config.prepare_row(row, context)

    has_workspace = _has_mapped_column(row, config.workspace_field)
    if not has_workspace:
        if config.validate_row is not None:
            config.validate_row(row, context)
        return

    row_workspace_id = getattr(row, config.workspace_field, None)
    is_allowed_unscoped = (
        row_workspace_id is None
        and config.allow_unscoped is not None
        and config.allow_unscoped(row)
    )
    if (
        row_workspace_id is None
        and context.operation == "new"
        and not is_allowed_unscoped
    ):
        setattr(row, config.workspace_field, context.workspace_id)
    elif not is_allowed_unscoped and row_workspace_id != context.workspace_id:
        raise ValueError("Workspace-owned rows must use the request workspace")

    if config.validate_row is not None:
        config.validate_row(row, context)

    # Hooks may derive scope from a parent, but they may never bypass the
    # common immutability and request-workspace invariants.
    if context.operation != "new":
        _guard_workspace_immutability(row, config)
    row_workspace_id = getattr(row, config.workspace_field, None)
    if (
        row_workspace_id is None
        and config.allow_unscoped is not None
        and config.allow_unscoped(row)
    ):
        return
    if row_workspace_id != context.workspace_id:
        raise ValueError("Workspace-owned rows must use the request workspace")
    if config.follow_foreign_keys and context.operation != "deleted":
        _refuse_parents_in_other_workspaces(context.session, row, config)


def _is_allowed_unscoped(row: Any, config: WorkspaceAuditConfig) -> bool:
    return (
        getattr(row, config.workspace_field, None) is None
        and config.allow_unscoped is not None
        and config.allow_unscoped(row)
    )


def _column_values(mapper: Any, row: Any, columns: Any) -> list[Any] | None:
    values = []
    for column in columns:
        try:
            key = mapper.get_property_by_column(column).key
        except UnmappedColumnError:
            return None
        value = getattr(row, key, None)
        if value is None:
            return None
        values.append(value)
    return values


def _pending_parent(
    session: Session,
    row: Any,
    target: Any,
    remote_columns: list[Any],
    values: list[Any],
) -> Any | None:
    for candidate in session.new:
        if candidate is row:
            continue
        mapper = inspect(candidate).mapper
        if target not in mapper.tables:
            continue
        if _column_values(mapper, candidate, remote_columns) == values:
            return candidate
    return None


def _known_workspace(
    session: Session,
    parent: Any,
    config: WorkspaceAuditConfig,
    resolving: frozenset[int],
) -> Any:
    if not _has_mapped_column(parent, config.workspace_field):
        return None
    workspace_id = getattr(parent, config.workspace_field, None)
    if workspace_id is None and inspect(parent).pending and id(parent) not in resolving:
        # A pending parent the flush has not reached yet: its own parents
        # decide, exactly as they will when the guard gets to it.
        workspaces = _parent_workspaces(session, parent, config, resolving)
        if len(workspaces) == 1:
            workspace_id = next(iter(workspaces))
    return workspace_id


def _parent_workspaces(
    session: Session,
    row: Any,
    config: WorkspaceAuditConfig,
    resolving: frozenset[int] = frozenset(),
) -> set[Any]:
    """Return the workspaces of the rows ``row`` points at.

    Loaded many-to-one relationships count, so a child attached to a pending
    parent object is covered before the flush copies the parent's key. Each
    foreign key whose target table has a workspace column is then resolved
    from pending rows in the session first, then from the database. Parents
    without a workspace (global rows) add nothing.
    """

    state = inspect(row)
    mapper = state.mapper
    resolving = resolving | {id(row)}
    workspaces: set[Any] = set()

    def add(parent: Any) -> None:
        workspace_id = _known_workspace(session, parent, config, resolving)
        if workspace_id is not None:
            workspaces.add(workspace_id)

    for relationship in mapper.relationships:
        if relationship.direction is not MANYTOONE:
            continue
        parent = state.attrs[relationship.key].loaded_value
        if parent is not NO_VALUE and parent is not None:
            add(parent)

    for table in mapper.tables:
        for constraint in table.foreign_key_constraints:
            target = constraint.referred_table
            target_workspace = target.c.get(config.workspace_field)
            if target_workspace is None:
                continue
            values = _column_values(
                mapper, row, [element.parent for element in constraint.elements]
            )
            if values is None:
                continue
            remote_columns = [element.column for element in constraint.elements]
            parent = _pending_parent(session, row, target, remote_columns, values)
            if parent is not None:
                add(parent)
                continue
            workspace_id = (
                session.connection()
                .execute(
                    select(target_workspace).where(
                        *(
                            column == value
                            for column, value in zip(remote_columns, values)
                        )
                    )
                )
                .scalars()
                .first()
            )
            if workspace_id is not None:
                workspaces.add(workspace_id)
    return workspaces


def _refuse_parents_in_other_workspaces(
    session: Session,
    row: Any,
    config: WorkspaceAuditConfig,
) -> None:
    row_workspace_id = getattr(row, config.workspace_field, None)
    for workspace_id in _parent_workspaces(session, row, config):
        if workspace_id != row_workspace_id:
            raise ValueError("Related row belongs to another workspace")


def _only_workspace(session: Session, row: Any, config: WorkspaceAuditConfig) -> Any:
    column = inspect(row).mapper.columns[config.workspace_field]
    for foreign_key in column.foreign_keys:
        workspace_ids = (
            session.connection()
            .execute(select(foreign_key.column).limit(2))
            .scalars()
            .all()
        )
        return workspace_ids[0] if len(workspace_ids) == 1 else None
    return None


def _guard_unbound_row(
    session: Session,
    row: Any,
    *,
    config: WorkspaceAuditConfig,
    operation: AuditOperation,
) -> None:
    """Apply the parent rules to a row written with no request context."""

    if not _has_mapped_column(row, config.workspace_field):
        return
    if _is_allowed_unscoped(row, config):
        return
    if operation == "new" and getattr(row, config.workspace_field, None) is None:
        workspace_id = None
        if config.follow_foreign_keys:
            workspaces = _parent_workspaces(session, row, config)
            if len(workspaces) > 1:
                raise ValueError("Related rows belong to different workspaces")
            workspace_id = next(iter(workspaces), None)
        if workspace_id is None and config.single_workspace_fallback:
            workspace_id = _only_workspace(session, row, config)
        if workspace_id is None:
            raise ValueError("Workspace-owned row has no unambiguous workspace")
        setattr(row, config.workspace_field, workspace_id)
        return
    if config.follow_foreign_keys:
        _refuse_parents_in_other_workspaces(session, row, config)


def _stamp_if_present(row: Any, field: str, actor_id: Any) -> None:
    if hasattr(row, field):
        setattr(row, field, actor_id)


def make_workspace_audit_guard(
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> BeforeFlushListener:
    """Build a SQLAlchemy ``before_flush`` listener.

    Ownership immutability is enforced even for background sessions with no
    request actor. Actor stamping and request-workspace validation activate
    only after :func:`bind_audit_context` has populated the session. With
    ``follow_foreign_keys`` or ``single_workspace_fallback`` on, new and
    updated rows in a session without that context get the parent rules
    described on :class:`WorkspaceAuditConfig`.
    """

    derives_workspace = config.follow_foreign_keys or config.single_workspace_fallback

    def before_flush(
        session: Session,
        _flush_context: Any,
        _instances: Any,
    ) -> None:
        actor_id = session.info.get(config.actor_info_key)
        workspace_id = session.info.get(config.workspace_info_key)

        for row in session.dirty:
            _guard_workspace_immutability(row, config)
        if derives_workspace and (actor_id is None or workspace_id is None):
            for row in session.new:
                _guard_unbound_row(session, row, config=config, operation="new")
            for row in session.dirty:
                _guard_unbound_row(session, row, config=config, operation="dirty")
        if actor_id is None:
            return

        for row in session.new:
            if workspace_id is not None:
                _guard_workspace_row(
                    row,
                    context=AuditRowContext(
                        session=session,
                        actor_id=actor_id,
                        workspace_id=workspace_id,
                        operation="new",
                    ),
                    config=config,
                )
            _stamp_if_present(row, config.created_by_field, actor_id)
            _stamp_if_present(row, config.updated_by_field, actor_id)

        for row in session.dirty:
            if workspace_id is not None:
                _guard_workspace_row(
                    row,
                    context=AuditRowContext(
                        session=session,
                        actor_id=actor_id,
                        workspace_id=workspace_id,
                        operation="dirty",
                    ),
                    config=config,
                )
            if session.is_modified(row, include_collections=True):
                _stamp_if_present(row, config.updated_by_field, actor_id)

        if workspace_id is not None:
            for row in session.deleted:
                _guard_workspace_row(
                    row,
                    context=AuditRowContext(
                        session=session,
                        actor_id=actor_id,
                        workspace_id=workspace_id,
                        operation="deleted",
                    ),
                    config=config,
                )

    return before_flush


def install_workspace_audit_guard(
    session_type: type[Session] = Session,
    *,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> BeforeFlushListener:
    """Install one configured guard and return it for optional removal.

    Applications should call this once from their DB/audit module. Importing
    the kit alone never installs a process-global SQLAlchemy listener.
    """

    listener = make_workspace_audit_guard(config)
    event.listen(session_type, "before_flush", listener)
    return listener


def remove_workspace_audit_guard(
    listener: BeforeFlushListener,
    session_type: type[Session] = Session,
) -> None:
    """Remove a listener returned by :func:`install_workspace_audit_guard`."""

    event.remove(session_type, "before_flush", listener)
