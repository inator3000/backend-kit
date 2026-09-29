"""The guard's opt-in parent rules: ``follow_foreign_keys`` and
``single_workspace_fallback`` (Steaminator's ``db/audit.py`` semantics)."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from inator_backend_kit.audit import (
    WorkspaceAuditConfig,
    bind_audit_context,
    install_workspace_audit_guard,
    remove_workspace_audit_guard,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import (
    Assignment,
    Base,
    Project,
    Tag,
    Task,
    Workspace,
    seed_rows,
)

WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()
PROJECT_A = uuid7()
PROJECT_B = uuid7()
TASK_A = uuid7()
TASK_A_ON_B = uuid7()

PARENT_RULES = WorkspaceAuditConfig(follow_foreign_keys=True)


def _engine(*workspace_ids: UUID) -> Engine:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            seed_rows(Workspace, *({"id": id_, "name": "w"} for id_ in workspace_ids))
        )
        if WORKSPACE_B in workspace_ids:
            connection.execute(
                seed_rows(
                    Project,
                    {"id": PROJECT_A, "workspace_id": WORKSPACE_A, "name": "a"},
                    {"id": PROJECT_B, "workspace_id": WORKSPACE_B, "name": "b"},
                )
            )
            connection.execute(
                seed_rows(
                    Task,
                    {
                        "id": TASK_A,
                        "workspace_id": WORKSPACE_A,
                        "project_id": PROJECT_A,
                        "title": "a",
                    },
                    # Written before any guard: a task of A on B's project.
                    {
                        "id": TASK_A_ON_B,
                        "workspace_id": WORKSPACE_A,
                        "project_id": PROJECT_B,
                        "title": "corrupt",
                    },
                )
            )
    return engine


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = _engine(WORKSPACE_A, WORKSPACE_B)
    yield engine
    engine.dispose()


def _session_type(config: WorkspaceAuditConfig) -> Iterator[type[Session]]:
    class GuardedSession(Session):
        pass

    listener = install_workspace_audit_guard(GuardedSession, config=config)
    try:
        yield GuardedSession
    finally:
        remove_workspace_audit_guard(listener, GuardedSession)


@pytest.fixture
def default_session() -> Iterator[type[Session]]:
    yield from _session_type(WorkspaceAuditConfig())


@pytest.fixture
def parent_session() -> Iterator[type[Session]]:
    yield from _session_type(PARENT_RULES)


@pytest.fixture
def fallback_session() -> Iterator[type[Session]]:
    yield from _session_type(
        WorkspaceAuditConfig(follow_foreign_keys=True, single_workspace_fallback=True)
    )


def _bound(session: Session, workspace_id: UUID = WORKSPACE_A) -> Session:
    bind_audit_context(session, actor_id="actor", workspace_id=workspace_id)
    return session


# Default configuration: nothing changes for the applications already on it.


def test_default_guard_still_accepts_a_child_of_another_workspaces_parent(
    engine: Engine, default_session: type[Session]
) -> None:
    with _bound(default_session(bind=engine)) as session:
        session.add(Task(project_id=PROJECT_B, title="t"))
        session.flush()


def test_default_guard_leaves_unbound_new_rows_to_the_application(
    engine: Engine, default_session: type[Session]
) -> None:
    with default_session(bind=engine) as session:
        tag = Tag(name="t")
        session.add(tag)
        session.flush()
        assert tag.workspace_id is None


# Bound request context: every child reference is checked.


def test_new_child_of_another_workspaces_parent_is_refused(
    engine: Engine, parent_session: type[Session]
) -> None:
    with _bound(parent_session(bind=engine)) as session:
        session.add(Task(project_id=PROJECT_B, title="t"))
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_child_attached_through_a_relationship_is_refused_before_the_key_is_copied(
    engine: Engine, parent_session: type[Session]
) -> None:
    with _bound(parent_session(bind=engine)) as session:
        project_b = session.execute(
            select(Project).where(Project.id == PROJECT_B)
        ).scalar_one()
        session.add(Task(project=project_b, title="t"))
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_moving_a_child_to_another_workspaces_parent_is_refused(
    engine: Engine, parent_session: type[Session]
) -> None:
    with _bound(parent_session(bind=engine)) as session:
        task = session.get(Task, TASK_A)
        assert task is not None
        task.project_id = PROJECT_B
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_child_of_a_same_workspace_parent_is_accepted(
    engine: Engine, parent_session: type[Session]
) -> None:
    with _bound(parent_session(bind=engine)) as session:
        task = Task(project_id=PROJECT_A, title="t")
        session.add(task)
        session.flush()
        assert task.workspace_id == WORKSPACE_A


def test_a_cross_linked_row_can_still_be_deleted(
    engine: Engine, parent_session: type[Session]
) -> None:
    # Deleting cannot link anything; refusing it would block the cleanup.
    with _bound(parent_session(bind=engine)) as session:
        task = session.get(Task, TASK_A_ON_B)
        assert task is not None
        session.delete(task)
        session.flush()


# No request context: ownership comes from the parents.


def test_unbound_child_takes_its_parents_workspace(
    engine: Engine, parent_session: type[Session]
) -> None:
    with parent_session(bind=engine) as session:
        task = Task(project_id=PROJECT_B, title="t")
        session.add(task)
        session.flush()
        assert task.workspace_id == WORKSPACE_B


def test_unbound_child_of_a_pending_parent_takes_the_pending_workspace(
    engine: Engine, parent_session: type[Session]
) -> None:
    project_id = uuid7()
    with parent_session(bind=engine) as session:
        task = Task(project_id=project_id, title="t")
        session.add(task)
        session.add(Project(id=project_id, workspace_id=WORKSPACE_B, name="p"))
        session.flush()
        assert task.workspace_id == WORKSPACE_B


def test_unbound_child_follows_a_pending_parent_that_has_no_workspace_yet(
    engine: Engine, parent_session: type[Session]
) -> None:
    with parent_session(bind=engine) as session:
        # The flush reaches the assignment before the task it cascades to.
        assignment = Assignment(task=Task(project_id=PROJECT_B, title="t"))
        session.add(assignment)
        session.flush()
        assert assignment.workspace_id == WORKSPACE_B
        assert assignment.task.workspace_id == WORKSPACE_B


def test_unbound_child_with_parents_in_two_workspaces_is_refused(
    engine: Engine, parent_session: type[Session]
) -> None:
    with parent_session(bind=engine) as session:
        session.add(Assignment(task_id=TASK_A, project_id=PROJECT_B))
        with pytest.raises(ValueError, match="different workspaces"):
            session.flush()


def test_unbound_child_with_an_explicit_other_workspace_is_refused(
    engine: Engine, parent_session: type[Session]
) -> None:
    with parent_session(bind=engine) as session:
        session.add(Task(workspace_id=WORKSPACE_A, project_id=PROJECT_B, title="t"))
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_unbound_update_to_another_workspaces_parent_is_refused(
    engine: Engine, parent_session: type[Session]
) -> None:
    with parent_session(bind=engine) as session:
        task = session.get(Task, TASK_A)
        assert task is not None
        task.project_id = PROJECT_B
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_unbound_row_without_parents_or_fallback_is_refused(
    parent_session: type[Session],
) -> None:
    engine = _engine(WORKSPACE_A)
    with parent_session(bind=engine) as session:
        session.add(Project(name="p"))
        with pytest.raises(ValueError, match="no unambiguous workspace"):
            session.flush()


# Single-workspace fallback.


def test_unbound_row_without_parents_takes_the_only_workspace(
    fallback_session: type[Session],
) -> None:
    engine = _engine(WORKSPACE_A)
    with fallback_session(bind=engine) as session:
        project = Project(name="p")
        session.add(project)
        session.flush()
        assert project.workspace_id == WORKSPACE_A


def test_fallback_needs_exactly_one_workspace(
    engine: Engine, fallback_session: type[Session]
) -> None:
    with fallback_session(bind=engine) as session:
        session.add(Project(name="p"))
        with pytest.raises(ValueError, match="no unambiguous workspace"):
            session.flush()


def test_allowed_global_rows_stay_global() -> None:
    single = _engine(WORKSPACE_A)
    config = WorkspaceAuditConfig(
        single_workspace_fallback=True,
        allow_unscoped=lambda row: isinstance(row, Tag),
    )
    for session_type in _session_type(config):
        with session_type(bind=single) as session:
            tag = Tag(name="global")
            session.add(tag)
            session.flush()
            assert tag.workspace_id is None
