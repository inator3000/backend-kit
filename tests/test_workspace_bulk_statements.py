"""Bulk INSERT and UPDATE statements stay inside the session's workspace.

The audit guard ran in ``before_flush``, which bulk statements never reach,
and the statement scope filtered SELECT, UPDATE and DELETE only. In a session
bound to workspace A, ``insert(...).from_select(select(Owned))`` copied B's
rows, ``session.execute(insert(Owned), [{"workspace_id": B}])`` wrote into B,
and ``update(Owned).values(workspace_id=B)`` moved A's rows into B, although
the guard promises ownership immutability "in every session".
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy import insert, literal, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit.audit import (
    UnscopedWorkspaceStatementError,
    bind_audit_context,
    install_workspace_audit_guard,
    install_workspace_statement_scope,
    remove_workspace_audit_guard,
    remove_workspace_statement_scope,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import Base, Project, Task, Workspace, seed_rows

A, B, PA, PB = uuid7(), uuid7(), uuid7(), uuid7()


class GuardedSession(Session):
    pass


class ScopedSession(Session):
    pass


class RequiredSession(Session):
    pass


@pytest.fixture(scope="module", autouse=True)
def listeners() -> Iterator[None]:
    installed = [
        (remove_workspace_audit_guard, install_workspace_audit_guard(GuardedSession), GuardedSession),
        (remove_workspace_audit_guard, install_workspace_audit_guard(ScopedSession), ScopedSession),
        (
            remove_workspace_statement_scope,
            install_workspace_statement_scope(ScopedSession, models=Base),
            ScopedSession,
        ),
        (
            remove_workspace_statement_scope,
            install_workspace_statement_scope(RequiredSession, models=Base, require_workspace=True),
            RequiredSession,
        ),
    ]
    yield
    for remove, listener, session_type in installed:
        remove(listener, session_type)


@pytest.fixture
def engine() -> Iterator[sa.Engine]:
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(seed_rows(Workspace, {"id": A, "name": "a"}, {"id": B, "name": "b"}))
        connection.execute(
            seed_rows(
                Project,
                {"id": PA, "workspace_id": A, "name": "a"},
                {"id": PB, "workspace_id": B, "name": "b-secret"},
            )
        )
    yield engine
    engine.dispose()


def _projects(engine: sa.Engine) -> set[tuple[str, str]]:
    table = Project.__table__
    with engine.connect() as connection:
        return {
            (name, "A" if workspace == A else "B")
            for name, workspace in connection.execute(select(table.c.name, table.c.workspace_id))
        }


def _session(session_type: type[Session], engine: sa.Engine, workspace=A) -> Session:
    session = session_type(bind=engine)
    if workspace is not None:
        bind_audit_context(session, actor_id="actor", workspace_id=workspace)
    return session


def test_insert_from_select_copies_only_the_sessions_workspace(engine: sa.Engine) -> None:
    with _session(ScopedSession, engine) as session:
        session.execute(
            insert(Task).from_select(
                ["id", "workspace_id", "project_id", "title"],
                select(Project.id, literal(A), literal(PA), Project.name),
            )
        )
        session.commit()
    with engine.connect() as connection:
        titles = connection.execute(select(Task.__table__.c.title)).scalars().all()
    assert titles == ["a"]


def test_insert_from_select_into_another_workspace_is_refused(engine: sa.Engine) -> None:
    # The rows are A's (the scope filters the select) but literal(B) would
    # write them into B.
    with _session(ScopedSession, engine) as session:
        with pytest.raises(ValueError, match="must use the request workspace"):
            session.execute(
                insert(Task).from_select(
                    ["id", "workspace_id", "project_id", "title"],
                    select(Project.id, literal(B), literal(PB), Project.name),
                )
            )
        session.rollback()
    with engine.connect() as connection:
        assert connection.execute(select(Task.__table__.c.title)).scalars().all() == []


def test_insert_from_select_without_a_workspace_fails_closed(engine: sa.Engine) -> None:
    with _session(RequiredSession, engine, workspace=None) as session:
        with pytest.raises(UnscopedWorkspaceStatementError):
            session.execute(
                insert(Task).from_select(
                    ["id", "workspace_id", "project_id", "title"],
                    select(Project.id, literal(A), literal(PA), Project.name),
                )
            )


@pytest.mark.parametrize("session_type", [GuardedSession, ScopedSession])
@pytest.mark.parametrize(
    "write",
    [
        lambda s: s.execute(insert(Project), [{"workspace_id": B, "name": "by-A"}]),
        lambda s: s.execute(insert(Project).values(workspace_id=B, name="by-A")),
        lambda s: s.execute(insert(Project).values([{"workspace_id": B, "name": "by-A"}])),
    ],
    ids=["executemany", "values", "multi-values"],
)
def test_a_bulk_insert_into_another_workspace_is_refused(
    engine: sa.Engine, session_type: type[Session], write
) -> None:
    with _session(session_type, engine) as session:
        with pytest.raises(ValueError, match="workspace"):
            write(session)
        session.rollback()
    assert ("by-A", "B") not in _projects(engine)


@pytest.mark.parametrize("session_type", [GuardedSession, ScopedSession])
def test_a_bulk_insert_into_the_sessions_workspace_is_written(
    engine: sa.Engine, session_type: type[Session]
) -> None:
    with _session(session_type, engine) as session:
        session.execute(insert(Project), [{"workspace_id": A, "name": "by-A"}])
        session.commit()
    assert ("by-A", "A") in _projects(engine)


@pytest.mark.parametrize("workspace", [A, None], ids=["bound", "unbound"])
@pytest.mark.parametrize(
    "move",
    [
        lambda s: s.execute(update(Project).values(workspace_id=B)),
        lambda s: s.execute(update(Project), [{"id": PA, "workspace_id": B}]),
    ],
    ids=["values", "by-primary-key"],
)
def test_a_bulk_update_never_moves_a_row_to_another_workspace(
    engine: sa.Engine, workspace, move
) -> None:
    with _session(GuardedSession, engine, workspace=workspace) as session:
        with pytest.raises(ValueError, match="Workspace ownership cannot be changed"):
            move(session)
        session.rollback()
    assert ("a", "A") in _projects(engine)


def test_a_bulk_update_of_other_columns_still_runs(engine: sa.Engine) -> None:
    with _session(ScopedSession, engine) as session:
        session.execute(update(Project).values(name="renamed"))
        session.commit()
    assert _projects(engine) == {("renamed", "A"), ("b-secret", "B")}


class _KeyedBase(DeclarativeBase):
    pass


class WorkspaceSetting(_KeyedBase):
    """A row keyed by its workspace, like a membership or a per-workspace setting."""

    __tablename__ = "workspace_settings"
    workspace_id: Mapped[str] = mapped_column(sa.String(36), primary_key=True)
    key: Mapped[str] = mapped_column(sa.String(32), primary_key=True)
    value: Mapped[str] = mapped_column(sa.String(32))


def test_a_bulk_update_by_a_key_holding_the_workspace_runs() -> None:
    # In a by-primary-key row the key columns find the row; workspace_id
    # there moves nothing, so the update of the other columns runs.
    engine = sa.create_engine("sqlite://")
    _KeyedBase.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            insert(WorkspaceSetting), [{"workspace_id": str(A), "key": "unit", "value": "kg"}]
        )
    try:
        with _session(GuardedSession, engine) as session:
            session.execute(
                update(WorkspaceSetting), [{"workspace_id": str(A), "key": "unit", "value": "lb"}]
            )
            session.commit()
        with engine.connect() as connection:
            rows = connection.execute(
                select(WorkspaceSetting.workspace_id, WorkspaceSetting.value)
            ).all()
        assert rows == [(str(A), "lb")]
        # With a WHERE clause or a Core-only strategy, every parameter is a SET
        # value: workspace_id there moves the row.
        moves = [
            lambda s: s.execute(update(WorkspaceSetting).values(workspace_id=str(B))),
            lambda s: s.execute(
                update(WorkspaceSetting).where(WorkspaceSetting.key == "unit"),
                {"workspace_id": str(B)},
            ),
            lambda s: s.execute(
                update(WorkspaceSetting)
                .where(WorkspaceSetting.key == sa.bindparam("k"))
                .execution_options(dml_strategy="core_only"),
                [{"k": "unit", "workspace_id": str(B)}],
            ),
        ]
        for move in moves:
            with _session(GuardedSession, engine) as session:
                with pytest.raises(ValueError, match="Workspace ownership cannot be changed"):
                    move(session)
                session.rollback()
        with engine.connect() as connection:
            assert connection.execute(select(WorkspaceSetting.workspace_id)).scalars().all() == [
                str(A)
            ]
    finally:
        engine.dispose()
