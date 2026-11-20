"""Request audit stamping and workspace ownership guards for SQLAlchemy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from sqlalchemy import and_, event, inspect, or_, select
from sqlalchemy.sql import Select
from sqlalchemy.sql.elements import BindParameter, ClauseElement, ColumnClause, Label
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import (
    MANYTOONE,
    DeclarativeBase,
    ORMExecuteState,
    Session,
    registry as Registry,
)
from sqlalchemy.orm.attributes import NO_VALUE
from sqlalchemy.orm.exc import UnmappedColumnError
from sqlalchemy.orm.util import LoaderCriteriaOption
from sqlalchemy.sql import util as sql_util


ACTOR_ID_INFO_KEY = "inator_actor_id"
WORKSPACE_ID_INFO_KEY = "inator_workspace_id"
INCLUDE_ALL_WORKSPACES_OPTION = "include_all_workspaces"
ALL_WORKSPACES_INFO_KEY = "inator_all_workspaces_reason"

AuditOperation = Literal["new", "dirty", "deleted"]
AllowUnscopedHook = Callable[[Any], bool]
BeforeFlushListener = Callable[[Session, Any, Any], None]
OrmExecuteListener = Callable[[ORMExecuteState], None]
# The bulk statement half of each installed guard, by the id of the
# before_flush listener the caller holds to remove both.
_BULK_GUARDS: dict[int, OrmExecuteListener] = {}


@dataclass(frozen=True, slots=True)
class AuditRowContext:
    """Verified context supplied to app-specific row hooks.

    ``actor_id`` is ``None`` in a session held to its workspace without an
    actor (``WorkspaceAuditConfig.scope_actorless_sessions``).
    """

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

    ``scope_actorless_sessions`` holds a session that has a workspace but no
    actor (a background job's) to that workspace exactly as a request
    session is held, only without actor stamping: a new row with no workspace
    takes the session's, and a new, changed or deleted row in another
    workspace is refused. Such a session no longer gets the unbound parent
    rules; with ``follow_foreign_keys`` its rows' parents are checked as a
    request's are. ``prepare_row`` and ``validate_row`` then also run for it,
    with ``actor_id`` ``None``. Off by default, which leaves such a session
    to the unbound rules, the same as one with no context at all.

    ``owned_mixin`` is the marker class of the models the statement scope
    filters (default :class:`~inator_backend_kit.models.WorkspaceOwnedMixin`):
    the scope given this config filters them (its own ``owned_mixin=`` must
    then be unset or the same), and the bulk guard takes an
    ``insert().from_select()``'s workspace column only from one of them.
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
    scope_actorless_sessions: bool = False
    owned_mixin: type | None = None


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
    """Remove request context before reusing a manually managed session.

    A :func:`declare_all_workspaces` declaration is removed as well.
    """

    session.info.pop(config.actor_info_key, None)
    session.info.pop(config.workspace_info_key, None)
    session.info.pop(ALL_WORKSPACES_INFO_KEY, None)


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

    Ownership immutability is enforced in every session, background sessions
    with no request actor included, on changed and on deleted rows. Actor
    stamping and request-workspace validation activate only after
    :func:`bind_audit_context` has populated the session; with
    ``scope_actorless_sessions`` the workspace validation also holds a
    session that has a workspace and no actor. With ``follow_foreign_keys``
    or ``single_workspace_fallback`` on, new and updated rows in a session
    without that context get the parent rules described on
    :class:`WorkspaceAuditConfig`.
    """

    derives_workspace = config.follow_foreign_keys or config.single_workspace_fallback

    def before_flush(
        session: Session,
        _flush_context: Any,
        _instances: Any,
    ) -> None:
        actor_id = session.info.get(config.actor_info_key)
        workspace_id = session.info.get(config.workspace_info_key)
        scoped = workspace_id is not None and (
            actor_id is not None or config.scope_actorless_sessions
        )

        # A DELETE names only the key, so a row whose workspace was changed
        # before it was deleted would remove the row in the workspace it was
        # loaded from.
        for row in (*session.dirty, *session.deleted):
            _guard_workspace_immutability(row, config)
        if derives_workspace and not scoped:
            for row in session.new:
                _guard_unbound_row(session, row, config=config, operation="new")
            for row in session.dirty:
                _guard_unbound_row(session, row, config=config, operation="dirty")
        if actor_id is None and not scoped:
            return

        for row in session.new:
            if scoped:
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
            if actor_id is not None:
                _stamp_if_present(row, config.created_by_field, actor_id)
                _stamp_if_present(row, config.updated_by_field, actor_id)

        for row in session.dirty:
            if scoped:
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
            if actor_id is not None and session.is_modified(
                row, include_collections=True
            ):
                _stamp_if_present(row, config.updated_by_field, actor_id)

        if scoped:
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


_UNKNOWN = object()


def _statement_value(value: Any) -> Any:
    """A DML value as Python, or ``_UNKNOWN`` for a SQL expression."""

    if isinstance(value, BindParameter):
        return _UNKNOWN if value.callable is not None else value.value
    if isinstance(value, ClauseElement):
        return _UNKNOWN
    return value


def _dml_rows(
    state: ORMExecuteState, *, identity: frozenset[str] = frozenset()
) -> list[dict[str, Any]]:
    """Every row of values a bulk INSERT or UPDATE writes, keyed by attribute.

    ``identity`` names attributes left out of parameter rows: in a bulk
    UPDATE by primary key they find the row, they never set it.
    """

    statement = state.statement
    rows: list[dict[str, Any]] = []
    single = getattr(statement, "_values", None)
    if single:
        rows.append(dict(single))
    for group in getattr(statement, "_multi_values", None) or ():
        rows.extend(dict(row) for row in group)
    ordered = getattr(statement, "_ordered_values", None)
    if ordered:
        rows.append(dict(ordered))
    parameters = state.parameters
    if isinstance(parameters, dict):
        parameters = [parameters]
    rows.extend(
        {key: value for key, value in row.items() if str(key) not in identity}
        for row in parameters or ()
        if isinstance(row, dict)
    )
    return [
        {str(getattr(key, "key", key)): _statement_value(value) for key, value in row.items()}
        for row in rows
    ]


def _bound_workspace(state: ORMExecuteState, config: WorkspaceAuditConfig) -> Any:
    """The workspace of a session the guard scopes, else ``None``."""

    workspace_id = state.session.info.get(config.workspace_info_key)
    actor_id = state.session.info.get(config.actor_info_key)
    if workspace_id is None or (actor_id is None and not config.scope_actorless_sessions):
        return None
    return workspace_id


def _check_from_select(
    statement: Any, workspace_field: str, workspace_id: Any, owned_mixin: type | None
) -> None:
    """Refuse ``insert().from_select()`` whose workspace column is neither an
    ORM column of a workspace-owned model (which the statement scope filters)
    nor a bound value equal to the session's workspace."""

    if owned_mixin is None:
        from .models import WorkspaceOwnedMixin

        owned_mixin = WorkspaceOwnedMixin

    source = getattr(statement, "select", None)
    names = getattr(statement, "_select_names", None)
    if source is None or names is None:
        return
    keys = [str(getattr(name, "key", name)) for name in names]
    if workspace_field not in keys:
        return
    # A compound select's later arms, a subquery's or a CTE's columns and a
    # Core table's columns are not what the scope filters: not read here.
    if isinstance(source, Select):
        selected = list(source.selected_columns)[keys.index(workspace_field)]
        if isinstance(selected, Label):
            selected = selected.element
        if isinstance(selected, BindParameter):
            if str(selected.effective_value) == str(workspace_id):
                return
        elif isinstance(selected, ColumnClause):
            # A model with the column but not the marker (a global-or-owned
            # tag) is not filtered by the scope: its rows can be anyone's.
            entity = selected._annotations.get("parententity")
            mapper = getattr(entity, "mapper", None)
            owned = mapper is not None and issubclass(mapper.class_, owned_mixin)
            column = mapper.columns.get(workspace_field) if owned else None
            if column is not None and selected.key == column.key:
                return
    raise ValueError(
        "Workspace-owned rows must use the request workspace: select the workspace "
        "column of a workspace-owned model or bind the session's workspace, or set "
        f"{INCLUDE_ALL_WORKSPACES_OPTION}=True for a deliberate cross-workspace copy"
    )


def _check_rows_by_primary_key(
    state: ORMExecuteState, mapper: Any, workspace_field: str, workspace_id: Any
) -> None:
    """Refuse a bulk UPDATE by primary key that names another workspace's row.

    Such an UPDATE gets no workspace criterion from the statement scope; the
    rows it names are read first, whatever workspace they are in.
    """

    if state.execution_options.get(INCLUDE_ALL_WORKSPACES_OPTION):
        return
    keys = list(mapper.primary_key)
    names = [mapper.get_property_by_column(column).key for column in keys]
    wanted = [
        tuple(row[name] for name in names)
        for row in state.parameters
        if isinstance(row, dict) and all(name in row for name in names)
    ]
    workspace_column = mapper.columns[workspace_field]
    for start in range(0, len(wanted), 500):
        chunk = wanted[start : start + 500]
        found = state.session.execute(
            select(workspace_column)
            .where(or_(*(and_(*(c == v for c, v in zip(keys, key))) for key in chunk)))
            .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
        ).scalars()
        if any(str(value) != str(workspace_id) for value in found):
            raise ValueError("Workspace-owned rows must use the request workspace")


def make_workspace_bulk_statement_guard(
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> OrmExecuteListener:
    """Build a ``do_orm_execute`` listener: the audit guard for bulk statements.

    ``session.execute(insert(...))`` and ``update(...)`` never reach
    ``before_flush``. On a mapper with the workspace column, in every session,
    a bulk UPDATE that sets the column is refused, as a unit-of-work change
    is. In a session the guard scopes (see :func:`make_workspace_audit_guard`)
    a bulk INSERT whose row names another workspace is refused; a value that
    is a SQL expression rather than a value cannot be read and is let through.
    ``insert().from_select()`` must take its workspace column from an ORM
    workspace column of an owned model it selects (``config.owned_mixin``,
    which the statement scope filters to the session's workspace) or from a
    bound value equal to the session's workspace; anything else (``literal(B)``,
    a model without the marker, a subquery's, a CTE's, a
    compound select's or a Core table's column) is refused. A bulk UPDATE by
    primary key there is refused when a row it names is another
    workspace's. ``include_all_workspaces=True`` on the statement skips both.
    """

    def do_orm_execute(state: ORMExecuteState) -> None:
        if not (state.is_insert or state.is_update):
            return
        mapper = state.bind_mapper
        if mapper is None or mapper.columns.get(config.workspace_field) is None:
            return
        if state.is_update:
            # A key column (``workspace_id`` of a (workspace_id, ...) key)
            # in a by-primary-key row names the row; the row cannot move.
            # Only there: with a WHERE clause, one parameter dict, or a
            # Core-only strategy, every parameter is a SET value.
            by_primary_key = (
                isinstance(state.parameters, list)
                and state.statement.whereclause is None
                and state.execution_options.get("dml_strategy", "auto") in ("auto", "bulk")
            )
            identity = (
                frozenset(
                    mapper.get_property_by_column(column).key for column in mapper.primary_key
                )
                if by_primary_key
                else frozenset()
            )
            if any(
                config.workspace_field in row for row in _dml_rows(state, identity=identity)
            ):
                raise ValueError("Workspace ownership cannot be changed")
            workspace_id = _bound_workspace(state, config)
            if by_primary_key and workspace_id is not None:
                _check_rows_by_primary_key(state, mapper, config.workspace_field, workspace_id)
            return
        rows = _dml_rows(state)
        workspace_id = _bound_workspace(state, config)
        if workspace_id is None:
            return
        if not state.execution_options.get(INCLUDE_ALL_WORKSPACES_OPTION):
            _check_from_select(
                state.statement, config.workspace_field, workspace_id, config.owned_mixin
            )
        for row in rows:
            value = row.get(config.workspace_field, _UNKNOWN)
            if value is not _UNKNOWN and str(value) != str(workspace_id):
                raise ValueError("Workspace-owned rows must use the request workspace")

    return do_orm_execute


def install_workspace_audit_guard(
    session_type: type[Session] = Session,
    *,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> BeforeFlushListener:
    """Install one configured guard and return it for optional removal.

    Applications should call this once from their DB/audit module. Importing
    the kit alone never installs a process-global SQLAlchemy listener. The
    unit-of-work guard (:func:`make_workspace_audit_guard`) and its bulk
    statement half (:func:`make_workspace_bulk_statement_guard`) are
    installed together, and removed together by
    :func:`remove_workspace_audit_guard`.
    """

    listener = make_workspace_audit_guard(config)
    bulk = make_workspace_bulk_statement_guard(config)
    event.listen(session_type, "before_flush", listener)
    event.listen(session_type, "do_orm_execute", bulk)
    _BULK_GUARDS[id(listener)] = bulk
    return listener


def remove_workspace_audit_guard(
    listener: BeforeFlushListener,
    session_type: type[Session] = Session,
) -> None:
    """Remove a listener returned by :func:`install_workspace_audit_guard`."""

    event.remove(session_type, "before_flush", listener)
    bulk = _BULK_GUARDS.pop(id(listener), None)
    if bulk is not None:
        event.remove(session_type, "do_orm_execute", bulk)


def _mapper_registry(models: Registry | type[DeclarativeBase]) -> Registry:
    if isinstance(models, Registry):
        return models
    mapper_registry = getattr(models, "registry", None)
    if not isinstance(mapper_registry, Registry):
        raise TypeError("models must be a SQLAlchemy registry or declarative base")
    return mapper_registry


class _WorkspaceCriteria(LoaderCriteriaOption):
    """``with_loader_criteria(entity, <workspace> == ..., include_aliases=True)``
    whose criterion is built against each entity it filters.

    SQLAlchemy resolves loader criteria for every entity it meets, aliases
    included, in ``_resolve_where_criteria``. Its lambda form builds the
    criterion there against the alias; a plain expression is returned
    unchanged, so the join to an ``aliased()`` entity got the base table's
    criterion: invalid SQL with an explicit ``ON`` clause, and no filter at
    all on the alias of a self-join. This class builds the plain expression
    per entity without the lambda form (see
    :func:`make_workspace_statement_scope` for why). Every copy shares one
    bound parameter, so a statement compiled once from the cache still takes
    each execution's workspace.
    """

    # The superclass's cache key: the base criterion carries the entity, the
    # column and the shared parameter.
    _traverse_internals = LoaderCriteriaOption._traverse_internals

    def __init__(self, entity: type, workspace_field: str, workspace_id: Any) -> None:
        criterion = getattr(entity, workspace_field) == workspace_id
        super().__init__(entity, criterion, include_aliases=True)
        self._workspace_field = workspace_field
        self._workspace_parameter = criterion.right

    def _resolve_where_criteria(self, ext_info: Any) -> Any:
        criterion = (
            getattr(ext_info.entity, self._workspace_field) == self._workspace_parameter
        )
        return sql_util._deep_annotate(
            criterion,
            {"for_loader_criteria": self},
            detect_subquery_cols=True,
            ind_cols_on_fromclause=True,
        )


class UnscopedWorkspaceStatementError(RuntimeError):
    """An ORM statement reached a workspace-owned model with no workspace.

    Raised by a statement scope installed with ``require_workspace=True``.
    """


class _RefuseUnscoped(_WorkspaceCriteria):
    """Raises wherever :class:`_WorkspaceCriteria` would add its criterion.

    SQLAlchemy resolves loader criteria while it compiles the statement, for
    every occurrence of the entity, so the refusal covers exactly the
    statements the bound scope would filter. A statement that fails to
    compile is never cached, and the option's class is part of the cache
    key, so a compiled form from a bound session is never reused here.
    """

    # Never served from the compiled cache: every statement compiles, so
    # every one reaches the refusal below.
    inherit_cache = False

    def _resolve_where_criteria(self, ext_info: Any) -> Any:
        raise UnscopedWorkspaceStatementError(
            f"ORM statement on workspace-owned {ext_info.mapper.class_.__name__} "
            "in a session with no workspace. Bind the request workspace with "
            "bind_audit_context(); for a deliberate cross-workspace read set "
            f"the execution option {INCLUDE_ALL_WORKSPACES_OPTION}=True on the "
            "statement or call declare_all_workspaces(session, reason=...)."
        )


def declare_all_workspaces(
    session: AsyncSession | Session,
    *,
    reason: str,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> None:
    """Declare that a session without a workspace reads every workspace.

    For a statement scope installed with ``require_workspace=True``: such a
    session's ORM statements run unscoped instead of raising
    :class:`UnscopedWorkspaceStatementError`. Meant for sessions that have no
    request workspace by design (maintenance scripts, cross-workspace jobs).
    ``reason`` is kept in ``session.info`` for debugging. A session that
    already carries a workspace is refused; :func:`clear_audit_context`
    removes the declaration.
    """

    if not reason or not reason.strip():
        raise ValueError("reason is required")
    if session.info.get(config.workspace_info_key) is not None:
        raise ValueError("Session is bound to a workspace")
    session.info[ALL_WORKSPACES_INFO_KEY] = reason


def make_workspace_statement_scope(
    models: Registry | type[DeclarativeBase],
    *,
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
    owned_mixin: type | None = None,
    require_workspace: bool = False,
) -> OrmExecuteListener:
    """Build a ``do_orm_execute`` listener that scopes ORM statements.

    Every ORM SELECT, UPDATE and DELETE, and the SELECT of an
    ``insert().from_select()``, run by a session whose info carries a
    workspace (see :func:`bind_audit_context`) gets
    the equivalent of ``with_loader_criteria(model, model.<workspace_field> ==
    workspace, include_aliases=True)`` for each mapped subclass of ``owned_mixin``
    (default :class:`~inator_backend_kit.models.WorkspaceOwnedMixin`) in
    ``models``. Joins, aliases, eager and lazy relationship loads and bulk
    ``update()``/``delete()`` are filtered with it. The execution option
    :data:`INCLUDE_ALL_WORKSPACES_OPTION` set to ``True`` lifts it for one
    statement; a session with no workspace gets no criteria.

    ``require_workspace=True`` makes the scope fail closed: in a session with
    no workspace, a statement that would have been filtered raises
    :class:`UnscopedWorkspaceStatementError` instead of running unfiltered,
    unless the statement carries :data:`INCLUDE_ALL_WORKSPACES_OPTION` or the
    session was passed to :func:`declare_all_workspaces`. Statements that
    touch no owned model run as before.

    The criteria are concrete expressions built per statement and per
    entity, not SQLAlchemy's documented lambda form: Nuitka-compiled
    functions do not expose the CPython bytecode SQLAlchemy's lambda analyser
    expects, and a packaged (Nuitka) Steaminator backend failed at startup
    with it. The concrete form works in source and compiled builds alike.
    """

    mapper_registry = _mapper_registry(models)
    if not callable(getattr(LoaderCriteriaOption, "_resolve_where_criteria", None)):
        # Without the hook aliases would silently get the base criterion.
        raise RuntimeError(
            "This SQLAlchemy version has no LoaderCriteriaOption."
            "_resolve_where_criteria; the workspace statement scope cannot "
            "filter aliased entities"
        )
    # One marker for the scope and the bulk guard: what the scope filters is
    # what the guard given the same config trusts a selected workspace column
    # from, so the kwarg may only repeat the marker the config resolves to.
    # Imported here so that importing the audit module stays SQLAlchemy-only.
    from .models import WorkspaceOwnedMixin

    guard_mixin = config.owned_mixin or WorkspaceOwnedMixin
    if owned_mixin is not None and owned_mixin is not guard_mixin:
        raise ValueError(
            "owned_mixin= names a different marker from the one the bulk guard "
            "trusts (WorkspaceAuditConfig.owned_mixin, WorkspaceOwnedMixin by "
            "default); set WorkspaceAuditConfig(owned_mixin=...) and pass that "
            "config to both installers"
        )
    owned_mixin = guard_mixin
    scoped_mixin = owned_mixin

    def do_orm_execute(state: ORMExecuteState) -> None:
        # An INSERT .. FROM SELECT reads like a SELECT; the criteria reach
        # its select through the statement's options.
        reads = state.is_insert and getattr(state.statement, "select", None) is not None
        if not (state.is_select or state.is_update or state.is_delete or reads):
            return
        if state.execution_options.get(INCLUDE_ALL_WORKSPACES_OPTION):
            return
        workspace_id = state.session.info.get(config.workspace_info_key)
        criteria: type[_WorkspaceCriteria] = _WorkspaceCriteria
        if workspace_id is None:
            if not require_workspace or state.session.info.get(
                ALL_WORKSPACES_INFO_KEY
            ):
                return
            criteria = _RefuseUnscoped
        options = tuple(
            criteria(mapper.class_, config.workspace_field, workspace_id)
            for mapper in mapper_registry.mappers
            if issubclass(mapper.class_, scoped_mixin)
        )
        if options:
            state.statement = state.statement.options(*options)

    return do_orm_execute


def install_workspace_statement_scope(
    session_type: type[Session] = Session,
    *,
    models: Registry | type[DeclarativeBase],
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
    owned_mixin: type | None = None,
    require_workspace: bool = False,
) -> OrmExecuteListener:
    """Install one statement scope and return it for optional removal.

    Opt-in like the audit guard: nothing is scoped until an application
    calls this once from its DB/audit module. ``require_workspace`` is
    described on :func:`make_workspace_statement_scope`.
    """

    listener = make_workspace_statement_scope(
        models,
        config=config,
        owned_mixin=owned_mixin,
        require_workspace=require_workspace,
    )
    event.listen(session_type, "do_orm_execute", listener)
    return listener


def remove_workspace_statement_scope(
    listener: OrmExecuteListener,
    session_type: type[Session] = Session,
) -> None:
    """Remove a listener returned by :func:`install_workspace_statement_scope`."""

    event.remove(session_type, "do_orm_execute", listener)
