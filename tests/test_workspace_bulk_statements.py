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
    WorkspaceAuditConfig,
    bind_audit_context,
    install_workspace_audit_guard,
    install_workspace_statement_scope,
    make_workspace_statement_scope,
    remove_workspace_audit_guard,
    remove_workspace_statement_scope,
)
from inator_backend_kit.ids import uuid7
from inator_backend_kit.models import WorkspaceOwnedMixin
from workspace_scope_models import Base, Project, Tag, Task, Workspace, seed_rows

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


def _into_tasks(source):
    return insert(Task).from_select(["id", "workspace_id", "project_id", "title"], source)


def _laundered_b(form: str):
    """A select whose workspace column is B's, one level below the select."""

    inner = select(
        Project.id.label("id"), literal(B).label("workspace_id"), Project.name.label("name")
    )
    if form in ("subquery", "cte"):
        q = inner.subquery() if form == "subquery" else inner.cte("src")
        return select(q.c.id, q.c.workspace_id, literal(PB), q.c.name)
    if form == "union":
        return sa.union_all(
            select(Project.id, Project.workspace_id, literal(PA), Project.name).where(sa.false()),
            select(Project.id, literal(B), literal(PB), Project.name),
        )
    if form == "unowned model":
        # Tag has the column but not the mixin: the scope never filters it.
        return select(Tag.id, Tag.workspace_id, literal(PB), Tag.name)
    # A Core table's column is never scoped: B's project, copied from A's session.
    projects = Project.__table__
    return select(projects.c.id, projects.c.workspace_id, literal(PB), projects.c.name).where(
        projects.c.workspace_id == B
    )


@pytest.mark.parametrize("form", ["subquery", "cte", "union", "core columns", "unowned model"])
def test_insert_from_select_naming_b_one_level_down_is_refused(engine: sa.Engine, form) -> None:
    with _session(ScopedSession, engine) as session:
        with pytest.raises(ValueError, match="include_all_workspaces"):
            session.execute(_into_tasks(_laundered_b(form)))
        session.rollback()
    with engine.connect() as connection:
        assert connection.execute(select(Task.__table__.c.title)).scalars().all() == []


def test_insert_from_select_of_the_orm_workspace_column_copies_the_sessions_rows(
    engine: sa.Engine,
) -> None:
    with _session(ScopedSession, engine) as session:
        session.execute(
            _into_tasks(select(Project.id, Project.workspace_id, literal(PA), Project.name))
        )
        session.commit()
    with engine.connect() as connection:
        rows = connection.execute(select(Task.__table__.c.title, Task.__table__.c.workspace_id))
        assert [(title, workspace == A) for title, workspace in rows] == [("a", True)]


def test_one_config_marks_what_the_scope_filters_and_the_guard_trusts(
    engine: sa.Engine,
) -> None:
    # The same config handed to both installers: the guard trusts a Tag
    # workspace column, so the scope has to filter Tag too.
    class SharedConfigSession(Session):
        pass

    config = WorkspaceAuditConfig(owned_mixin=Tag)
    guard = install_workspace_audit_guard(SharedConfigSession, config=config)
    scope = install_workspace_statement_scope(SharedConfigSession, models=Base, config=config)
    try:
        with engine.begin() as connection:
            connection.execute(
                seed_rows(
                    Tag,
                    {"id": uuid7(), "workspace_id": A, "name": "a-tag"},
                    {"id": uuid7(), "workspace_id": B, "name": "b-secret"},
                )
            )
        with _session(SharedConfigSession, engine) as session:
            assert session.scalars(select(Tag.name)).all() == ["a-tag"]
            session.execute(_into_tasks(select(Tag.id, Tag.workspace_id, literal(PA), Tag.name)))
            session.commit()
    finally:
        remove_workspace_statement_scope(scope, SharedConfigSession)
        remove_workspace_audit_guard(guard, SharedConfigSession)
    with engine.connect() as connection:
        rows = connection.execute(select(Task.__table__.c.title, Task.__table__.c.workspace_id))
        assert [(title, workspace == A) for title, workspace in rows] == [("a-tag", True)]


@pytest.mark.parametrize(
    ("config", "owned_mixin"),
    [
        (WorkspaceAuditConfig(owned_mixin=Tag), WorkspaceOwnedMixin),
        # The guard's default config trusts WorkspaceOwnedMixin models, which
        # a scope filtering only Tag would leave unfiltered.
        (WorkspaceAuditConfig(), Tag),
    ],
    ids=["config names another", "kwarg only"],
)
def test_a_scope_marker_other_than_the_guards_is_refused(config, owned_mixin) -> None:
    with pytest.raises(ValueError, match="different marker"):
        make_workspace_statement_scope(Base, config=config, owned_mixin=owned_mixin)


@pytest.mark.parametrize("session_type", [GuardedSession, ScopedSession])
def test_a_bulk_update_by_primary_key_of_bs_row_is_refused(engine: sa.Engine, session_type) -> None:
    with _session(session_type, engine) as session:
        with pytest.raises(ValueError, match="must use the request workspace"):
            session.execute(update(Project), [{"id": PB, "name": "by-A"}])
        session.rollback()
        session.execute(update(Project), [{"id": PA, "name": "renamed"}])
        session.commit()
    assert _projects(engine) == {("renamed", "A"), ("b-secret", "B")}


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
            insert(WorkspaceSetting),
            [
                {"workspace_id": str(A), "key": "unit", "value": "kg"},
                {"workspace_id": str(B), "key": "unit", "value": "st"},
            ],
        )
    try:
        with _session(GuardedSession, engine) as session:
            session.execute(
                update(WorkspaceSetting), [{"workspace_id": str(A), "key": "unit", "value": "lb"}]
            )
            session.commit()
        # B's row named by its key from A's session: refused, B's value stays.
        with _session(GuardedSession, engine) as session:
            with pytest.raises(ValueError, match="must use the request workspace"):
                session.execute(
                    update(WorkspaceSetting),
                    [{"workspace_id": str(B), "key": "unit", "value": "hacked"}],
                )
            session.rollback()
        with engine.connect() as connection:
            rows = connection.execute(
                select(WorkspaceSetting.workspace_id, WorkspaceSetting.value).order_by(
                    WorkspaceSetting.value
                )
            ).all()
        assert sorted(rows) == sorted([(str(A), "lb"), (str(B), "st")])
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
            assert sorted(
                connection.execute(select(WorkspaceSetting.workspace_id)).scalars().all()
            ) == sorted([str(A), str(B)])
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_a_bulk_update_by_primary_key_is_checked_on_an_async_session(tmp_path) -> None:
    # The check reads the named rows from inside the statement, as an
    # application's AsyncSession runs it.
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'a.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                seed_rows(Workspace, {"id": A, "name": "a"}, {"id": B, "name": "b"})
            )
            await connection.execute(
                seed_rows(
                    Project,
                    {"id": PA, "workspace_id": A, "name": "a"},
                    {"id": PB, "workspace_id": B, "name": "b-secret"},
                )
            )
        sessions = async_sessionmaker(engine, sync_session_class=GuardedSession)
        async with sessions() as session:
            bind_audit_context(session.sync_session, actor_id="actor", workspace_id=A)
            with pytest.raises(ValueError, match="must use the request workspace"):
                await session.execute(update(Project), [{"id": PB, "name": "by-A"}])
            await session.rollback()
            bind_audit_context(session.sync_session, actor_id="actor", workspace_id=A)
            await session.execute(update(Project), [{"id": PA, "name": "renamed"}])
            await session.commit()
        async with engine.connect() as connection:
            names = (await connection.execute(select(Project.__table__.c.name))).scalars().all()
        assert sorted(names) == ["b-secret", "renamed"]
    finally:
        await engine.dispose()
