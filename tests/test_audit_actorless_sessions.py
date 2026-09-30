"""A session with a workspace and no actor, and ownership on deleted rows.

A background job's session carries a workspace (``workspace_info_key``) and
no actor. ``scope_actorless_sessions`` holds it to that workspace the way a
request session is held; without the option it gets the unbound parent
rules, like a session with no context at all. ``workspace_id`` can never
change, on a deleted row either, whatever the session carries.
"""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

import pytest
from sqlalchemy import Engine, String, Uuid, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit.audit import (
    WORKSPACE_ID_INFO_KEY,
    AuditRowContext,
    WorkspaceAuditConfig,
    bind_audit_context,
    install_workspace_audit_guard,
    remove_workspace_audit_guard,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import Base, Project, Tag, Task, Workspace, seed_rows

WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()
PROJECT_A = uuid7()
PROJECT_B = uuid7()
TASK_A = uuid7()
TASK_B = uuid7()
NOTE_A = uuid7()

# The guard as Steaminator configures it, with and without the new option.
PARENT_RULES = WorkspaceAuditConfig(
    follow_foreign_keys=True, single_workspace_fallback=True
)
ACTORLESS_SCOPE = WorkspaceAuditConfig(
    follow_foreign_keys=True,
    single_workspace_fallback=True,
    scope_actorless_sessions=True,
)

# The guard's message names the request workspace; for these sessions it is
# the workspace the session carries.
REFUSED_OTHER_WORKSPACE = pytest.raises(ValueError, match="request workspace")
REFUSED_OWNERSHIP_CHANGE = pytest.raises(ValueError, match="cannot be changed")


class NoteBase(DeclarativeBase):
    pass


class Note(NoteBase):
    """A workspace row that records who created it and who last changed it."""

    __tablename__ = "actorless_notes"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    workspace_id: Mapped[UUID] = mapped_column(Uuid)
    text: Mapped[str] = mapped_column(String(64))
    created_by_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    updated_by_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    NoteBase.metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(
            seed_rows(
                Workspace,
                {"id": WORKSPACE_A, "name": "a"},
                {"id": WORKSPACE_B, "name": "b"},
            )
        )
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
                {
                    "id": TASK_B,
                    "workspace_id": WORKSPACE_B,
                    "project_id": PROJECT_B,
                    "title": "b",
                },
            )
        )
        connection.execute(
            seed_rows(
                Note,
                {
                    "id": NOTE_A,
                    "workspace_id": WORKSPACE_A,
                    "text": "a",
                    "created_by_id": "author",
                    "updated_by_id": "editor",
                },
            )
        )
    yield engine
    engine.dispose()


def _guarded(config: WorkspaceAuditConfig) -> Iterator[type[Session]]:
    class GuardedSession(Session):
        pass

    listener = install_workspace_audit_guard(GuardedSession, config=config)
    try:
        yield GuardedSession
    finally:
        remove_workspace_audit_guard(listener, GuardedSession)


@pytest.fixture
def scoped_type() -> Iterator[type[Session]]:
    yield from _guarded(ACTORLESS_SCOPE)


@pytest.fixture
def unscoped_type() -> Iterator[type[Session]]:
    yield from _guarded(PARENT_RULES)


def _background(session: Session, workspace_id: UUID = WORKSPACE_A) -> Session:
    session.info[WORKSPACE_ID_INFO_KEY] = workspace_id
    return session


def _request(session: Session) -> Session:
    bind_audit_context(session, actor_id="actor", workspace_id=WORKSPACE_A)
    return session


def _system(session: Session) -> Session:
    return session


def _task(session: Session, task_id: UUID) -> Task:
    # Loaded past any statement scope, as `include_all_workspaces` would.
    return session.execute(select(Task).where(Task.id == task_id)).scalar_one()


# The option on: the session's workspace, as for a request.


def test_a_new_row_takes_the_sessions_workspace_with_no_parent_to_follow(
    engine: Engine, scoped_type: type[Session]
) -> None:
    # Two workspaces and no parent: only the session can say which one.
    with _background(scoped_type(bind=engine)) as session:
        project = Project(name="p")
        session.add(project)
        session.flush()
        assert project.workspace_id == WORKSPACE_A


def test_a_new_row_in_another_workspace_is_refused(
    engine: Engine, scoped_type: type[Session]
) -> None:
    with _background(scoped_type(bind=engine)) as session:
        session.add(Project(workspace_id=WORKSPACE_B, name="p"))
        with REFUSED_OTHER_WORKSPACE:
            session.flush()


def test_a_new_row_under_another_workspaces_parent_is_refused(
    engine: Engine, scoped_type: type[Session]
) -> None:
    # Unscoped, this row would quietly take B from its parent.
    with _background(scoped_type(bind=engine)) as session:
        session.add(Task(project_id=PROJECT_B, title="t"))
        with pytest.raises(ValueError, match="another workspace"):
            session.flush()


def test_another_workspaces_row_cannot_be_changed(
    engine: Engine, scoped_type: type[Session]
) -> None:
    with _background(scoped_type(bind=engine)) as session:
        _task(session, TASK_B).title = "changed"
        with REFUSED_OTHER_WORKSPACE:
            session.flush()


def test_another_workspaces_row_cannot_be_deleted(
    engine: Engine, scoped_type: type[Session]
) -> None:
    with _background(scoped_type(bind=engine)) as session:
        session.delete(_task(session, TASK_B))
        with REFUSED_OTHER_WORKSPACE:
            session.flush()
    with Session(engine) as check:
        assert check.get(Task, TASK_B) is not None


def test_own_rows_are_written_and_deleted(
    engine: Engine, scoped_type: type[Session]
) -> None:
    with _background(scoped_type(bind=engine)) as session:
        task = Task(project_id=PROJECT_A, title="t")
        session.add(task)
        _task(session, TASK_A).title = "changed"
        session.flush()
        session.delete(task)
        session.flush()
        assert task.workspace_id == WORKSPACE_A


def test_a_change_keeps_the_rows_recorded_actors(
    engine: Engine, scoped_type: type[Session]
) -> None:
    # No actor is bound, so there is nobody to stamp: the last request's
    # actor stays on the row.
    with _background(scoped_type(bind=engine)) as session:
        note = session.get(Note, NOTE_A)
        assert note is not None
        note.text = "changed"
        added = Note(text="new")
        session.add(added)
        session.flush()
        assert (note.created_by_id, note.updated_by_id) == ("author", "editor")
        assert (added.created_by_id, added.updated_by_id) == (None, None)


def test_hooks_run_with_no_actor(engine: Engine) -> None:
    seen: list[tuple[str, object, object]] = []

    def validate_row(row: object, context: AuditRowContext) -> None:
        seen.append((context.operation, context.actor_id, context.workspace_id))

    config = WorkspaceAuditConfig(
        scope_actorless_sessions=True, validate_row=validate_row
    )
    for session_type in _guarded(config):
        with _background(session_type(bind=engine)) as session:
            session.add(Project(name="p"))
            session.flush()
    assert seen == [("new", None, WORKSPACE_A)]


def test_allowed_global_rows_stay_global(engine: Engine) -> None:
    config = WorkspaceAuditConfig(
        scope_actorless_sessions=True,
        allow_unscoped=lambda row: isinstance(row, Tag),
    )
    for session_type in _guarded(config):
        with _background(session_type(bind=engine)) as session:
            tag = Tag(name="global")
            session.add(tag)
            session.flush()
            assert tag.workspace_id is None


# The option off: the unbound rules, as before.


def test_without_the_option_a_new_row_follows_its_parent(
    engine: Engine, unscoped_type: type[Session]
) -> None:
    with _background(unscoped_type(bind=engine)) as session:
        task = Task(project_id=PROJECT_B, title="t")
        session.add(task)
        session.flush()
        assert task.workspace_id == WORKSPACE_B


def test_the_option_leaves_a_session_with_no_workspace_to_the_unbound_rules(
    engine: Engine, scoped_type: type[Session]
) -> None:
    with scoped_type(bind=engine) as session:
        task = Task(project_id=PROJECT_B, title="t")
        session.add(task)
        session.flush()
        assert task.workspace_id == WORKSPACE_B


# Ownership never changes, on a deleted row either, in any session.


@pytest.mark.parametrize("bind", [_request, _background, _system])
@pytest.mark.parametrize(
    "config",
    [WorkspaceAuditConfig(), PARENT_RULES, ACTORLESS_SCOPE],
    ids=["default", "parent-rules", "actorless-scope"],
)
def test_a_row_cannot_be_moved_into_a_workspace_and_deleted_there(
    engine: Engine, bind, config: WorkspaceAuditConfig
) -> None:
    # The DELETE names only the key, so it would remove B's task although the
    # session sees it as A's. A task has no children, so nothing autoflushes
    # the change as an update first.
    for session_type in _guarded(config):
        with bind(session_type(bind=engine)) as session:
            moved = _task(session, TASK_B)
            moved.workspace_id = WORKSPACE_A
            session.delete(moved)
            with REFUSED_OWNERSHIP_CHANGE:
                session.flush()
    with Session(engine) as check:
        assert check.get(Task, TASK_B) is not None
