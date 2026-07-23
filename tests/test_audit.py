from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Integer, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit.audit import (
    AuditRowContext,
    WorkspaceAuditConfig,
    bind_audit_context,
    clear_audit_context,
    install_workspace_audit_guard,
    remove_workspace_audit_guard,
)


class Base(DeclarativeBase):
    pass


class WorkspaceRecord(Base):
    __tablename__ = "workspace_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workspace_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str] = mapped_column(String)


class GlobalRecord(Base):
    __tablename__ = "global_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workspace_id: Mapped[str | None] = mapped_column(String, nullable=True)
    created_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    origin: Mapped[str] = mapped_column(String)


class AuditOnlyRecord(Base):
    __tablename__ = "audit_only_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str] = mapped_column(String)


@pytest.fixture
def engine():
    value = create_engine("sqlite://")
    Base.metadata.create_all(value)
    return value


@pytest.fixture
def guarded_session_type() -> Iterator[type[Session]]:
    class GuardedSession(Session):
        pass

    listener = install_workspace_audit_guard(GuardedSession)
    try:
        yield GuardedSession
    finally:
        remove_workspace_audit_guard(listener, GuardedSession)


def test_guard_assigns_workspace_and_stamps_create_and_update(
    engine,
    guarded_session_type: type[Session],
) -> None:
    with guarded_session_type(bind=engine, expire_on_commit=False) as session:
        bind_audit_context(
            session,
            actor_id="actor-a",
            workspace_id="workspace-a",
        )
        row = WorkspaceRecord(name="First")
        session.add(row)
        session.flush()

        assert row.workspace_id == "workspace-a"
        assert row.created_by_id == "actor-a"
        assert row.updated_by_id == "actor-a"

        bind_audit_context(
            session,
            actor_id="actor-b",
            workspace_id="workspace-a",
        )
        row.name = "Second"
        session.flush()

        assert row.created_by_id == "actor-a"
        assert row.updated_by_id == "actor-b"


def test_guard_rejects_wrong_or_changed_workspace(
    engine,
    guarded_session_type: type[Session],
) -> None:
    with guarded_session_type(bind=engine, expire_on_commit=False) as session:
        bind_audit_context(
            session,
            actor_id="actor-a",
            workspace_id="workspace-a",
        )
        session.add(
            WorkspaceRecord(
                workspace_id="workspace-b",
                name="Wrong",
            )
        )
        with pytest.raises(ValueError, match="request workspace"):
            session.flush()
        session.rollback()

        row = WorkspaceRecord(
            workspace_id="workspace-a",
            name="Original",
        )
        session.add(row)
        session.commit()
        clear_audit_context(session)

        row.workspace_id = "workspace-b"
        with pytest.raises(ValueError, match="cannot be changed"):
            session.flush()


def test_guard_stamps_non_workspace_rows(
    engine,
    guarded_session_type: type[Session],
) -> None:
    with guarded_session_type(bind=engine, expire_on_commit=False) as session:
        bind_audit_context(
            session,
            actor_id="actor-a",
            workspace_id="workspace-a",
        )
        row = AuditOnlyRecord(name="Audit me")
        session.add(row)
        session.flush()

        assert row.created_by_id == "actor-a"
        assert row.updated_by_id == "actor-a"


def test_guard_rejects_cross_workspace_deletes(
    engine,
    guarded_session_type: type[Session],
) -> None:
    with Session(engine) as seed_session:
        seed_session.add(
            WorkspaceRecord(
                workspace_id="workspace-b",
                name="Other workspace",
            )
        )
        seed_session.commit()

    with guarded_session_type(bind=engine) as session:
        row = session.get(WorkspaceRecord, 1)
        assert row is not None
        bind_audit_context(
            session,
            actor_id="actor-a",
            workspace_id="workspace-a",
        )
        session.delete(row)

        with pytest.raises(ValueError, match="request workspace"):
            session.flush()


def test_config_supports_intentional_global_rows_and_domain_hooks(engine) -> None:
    operations: list[tuple[str, str]] = []

    def prepare_row(row: Any, context: AuditRowContext) -> None:
        operations.append(("prepare", context.operation))

    def validate_row(row: Any, context: AuditRowContext) -> None:
        assert context.actor_id == "actor-a"
        assert context.workspace_id == "workspace-a"
        operations.append(("validate", context.operation))

    config = WorkspaceAuditConfig(
        allow_unscoped=lambda row: (
            isinstance(row, GlobalRecord) and row.origin == "system"
        ),
        prepare_row=prepare_row,
        validate_row=validate_row,
    )

    class CustomGuardedSession(Session):
        pass

    listener = install_workspace_audit_guard(
        CustomGuardedSession,
        config=config,
    )
    try:
        with CustomGuardedSession(bind=engine, expire_on_commit=False) as session:
            bind_audit_context(
                session,
                actor_id="actor-a",
                workspace_id="workspace-a",
                config=config,
            )
            row = GlobalRecord(origin="system")
            session.add(row)
            session.flush()

            assert row.workspace_id is None
            assert row.created_by_id == "actor-a"
            assert operations == [("prepare", "new"), ("validate", "new")]
    finally:
        remove_workspace_audit_guard(listener, CustomGuardedSession)


def test_custom_hooks_cannot_bypass_workspace_immutability(engine) -> None:
    with Session(engine) as seed_session:
        seed_session.add(
            WorkspaceRecord(
                workspace_id="workspace-a",
                name="Original",
            )
        )
        seed_session.commit()

    def prepare_row(row: Any, context: AuditRowContext) -> None:
        if isinstance(row, WorkspaceRecord) and context.operation == "dirty":
            row.workspace_id = context.workspace_id

    config = WorkspaceAuditConfig(prepare_row=prepare_row)

    class CustomGuardedSession(Session):
        pass

    listener = install_workspace_audit_guard(
        CustomGuardedSession,
        config=config,
    )
    try:
        with CustomGuardedSession(bind=engine) as session:
            row = session.get(WorkspaceRecord, 1)
            assert row is not None
            bind_audit_context(
                session,
                actor_id="actor-b",
                workspace_id="workspace-b",
                config=config,
            )
            row.name = "Changed"

            with pytest.raises(ValueError, match="cannot be changed"):
                session.flush()
    finally:
        remove_workspace_audit_guard(listener, CustomGuardedSession)


def test_audit_context_requires_both_verified_values(engine) -> None:
    with Session(engine) as session:
        with pytest.raises(ValueError, match="actor_id"):
            bind_audit_context(
                session,
                actor_id=None,
                workspace_id="workspace-a",
            )
        with pytest.raises(ValueError, match="workspace_id"):
            bind_audit_context(
                session,
                actor_id="actor-a",
                workspace_id=None,
            )

        bind_audit_context(
            session,
            actor_id="actor-a",
            workspace_id="workspace-a",
        )
        clear_audit_context(session)

        assert "inator_actor_id" not in session.info
        assert "inator_workspace_id" not in session.info
