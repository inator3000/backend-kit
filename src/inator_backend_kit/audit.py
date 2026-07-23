"""Request audit stamping and workspace ownership guards for SQLAlchemy."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal

from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session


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
    """

    actor_info_key: str = ACTOR_ID_INFO_KEY
    workspace_info_key: str = WORKSPACE_ID_INFO_KEY
    workspace_field: str = "workspace_id"
    created_by_field: str = "created_by_id"
    updated_by_field: str = "updated_by_id"
    allow_unscoped: AllowUnscopedHook | None = None
    prepare_row: RowHook | None = None
    validate_row: RowHook | None = None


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


def _stamp_if_present(row: Any, field: str, actor_id: Any) -> None:
    if hasattr(row, field):
        setattr(row, field, actor_id)


def make_workspace_audit_guard(
    config: WorkspaceAuditConfig = DEFAULT_WORKSPACE_AUDIT_CONFIG,
) -> BeforeFlushListener:
    """Build a SQLAlchemy ``before_flush`` listener.

    Ownership immutability is enforced even for background sessions with no
    request actor. Actor stamping and request-workspace validation activate
    only after :func:`bind_audit_context` has populated the session.
    """

    def before_flush(
        session: Session,
        _flush_context: Any,
        _instances: Any,
    ) -> None:
        actor_id = session.info.get(config.actor_info_key)
        workspace_id = session.info.get(config.workspace_info_key)

        for row in session.dirty:
            _guard_workspace_immutability(row, config)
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
