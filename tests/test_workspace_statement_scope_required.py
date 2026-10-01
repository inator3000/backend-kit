"""A statement scope with ``require_workspace`` fails closed.

Without the option a session that never got a workspace runs every ORM
statement unfiltered, so a forgotten ``bind_audit_context`` reads and
updates every workspace's rows. With it such a statement raises, unless it
says it wants every workspace.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, create_engine, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session, aliased

from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    UnscopedWorkspaceStatementError,
    bind_audit_context,
    clear_audit_context,
    declare_all_workspaces,
    install_workspace_statement_scope,
    remove_workspace_statement_scope,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import Base, Project, Tag, Task, Workspace, seed_rows

WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()
PROJECT_A = uuid7()
PROJECT_B = uuid7()


def _seed(connection) -> None:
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
            {"workspace_id": WORKSPACE_A, "project_id": PROJECT_A, "title": "a"},
            {"workspace_id": WORKSPACE_B, "project_id": PROJECT_B, "title": "b"},
        )
    )
    connection.execute(
        seed_rows(Tag, {"workspace_id": None, "name": "global"}),
    )


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as connection:
        _seed(connection)
    yield engine
    engine.dispose()


def _installed(**kwargs) -> Iterator[type[Session]]:
    class ScopedSession(Session):
        pass

    listener = install_workspace_statement_scope(ScopedSession, **kwargs)
    try:
        yield ScopedSession
    finally:
        remove_workspace_statement_scope(listener, ScopedSession)


@pytest.fixture
def strict_session() -> Iterator[type[Session]]:
    yield from _installed(models=Base, require_workspace=True)


@pytest.fixture
def lenient_session() -> Iterator[type[Session]]:
    yield from _installed(models=Base)


def _project_names(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return sorted(connection.execute(select(Project.name)).scalars())


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param(lambda: select(Project.name), id="select"),
        pytest.param(
            lambda: select(func.count()).select_from(Project), id="aggregate"
        ),
        pytest.param(lambda: select(aliased(Task).title), id="alias"),
        pytest.param(
            lambda: select(Workspace.name).where(
                Workspace.id.in_(select(Task.workspace_id))
            ),
            id="owned-model-only-in-subquery",
        ),
        pytest.param(
            lambda: select(Task.title).join(Task.project), id="join"
        ),
    ],
)
def test_reads_without_a_workspace_raise(
    engine: Engine, strict_session: type[Session], statement
) -> None:
    with strict_session(bind=engine) as session:
        with pytest.raises(UnscopedWorkspaceStatementError, match="no workspace"):
            session.execute(statement())


def test_get_and_lazy_loads_without_a_workspace_raise(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        with pytest.raises(UnscopedWorkspaceStatementError, match="Project"):
            session.get(Project, PROJECT_B)
        task = session.scalars(
            select(Task).execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
        ).first()
        with pytest.raises(UnscopedWorkspaceStatementError, match="Project"):
            task.project


def test_bulk_writes_without_a_workspace_raise_and_change_nothing(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        with pytest.raises(UnscopedWorkspaceStatementError):
            session.execute(update(Project).values(name="renamed"))
        with pytest.raises(UnscopedWorkspaceStatementError):
            session.execute(delete(Project))
        session.commit()
    assert _project_names(engine) == ["a", "b"]


def test_the_lenient_scope_reads_every_workspace_without_a_workspace(
    engine: Engine, lenient_session: type[Session]
) -> None:
    # The default stays fail-open: an application that has not opted in
    # keeps today's behaviour.
    with lenient_session(bind=engine) as session:
        assert sorted(session.scalars(select(Project.name))) == ["a", "b"]


def test_statements_on_models_outside_the_scope_still_run(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        assert sorted(session.scalars(select(Workspace.name))) == ["a", "b"]
        assert session.scalars(select(Tag.name)).all() == ["global"]


def test_a_bound_session_is_still_scoped(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        bind_audit_context(session, actor_id="actor", workspace_id=WORKSPACE_A)
        assert session.scalars(select(Project.name)).all() == ["a"]
        assert session.get(Project, PROJECT_B) is None


def test_a_statement_compiled_for_a_bound_session_still_raises_unbound(
    engine: Engine, strict_session: type[Session]
) -> None:
    # The same statement object, first compiled (and cached) for a bound
    # session, must not run unfiltered from the cache in an unbound one.
    statement = select(Project.name).where(
        Project.id.in_(select(Task.project_id))
    )
    with strict_session(bind=engine) as session:
        bind_audit_context(session, actor_id="actor", workspace_id=WORKSPACE_A)
        assert session.scalars(statement).all() == ["a"]
    for _ in range(2):
        with strict_session(bind=engine) as session:
            with pytest.raises(UnscopedWorkspaceStatementError):
                session.execute(statement)
    with strict_session(bind=engine) as session:
        bind_audit_context(session, actor_id="actor", workspace_id=WORKSPACE_B)
        assert session.scalars(statement).all() == ["b"]


def test_one_statement_may_ask_for_every_workspace(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        names = session.scalars(
            select(Project.name).execution_options(
                **{INCLUDE_ALL_WORKSPACES_OPTION: True}
            )
        )
        assert sorted(names) == ["a", "b"]
        with pytest.raises(UnscopedWorkspaceStatementError):
            session.execute(select(Project.name))


def test_a_declared_session_reads_every_workspace_until_cleared(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        declare_all_workspaces(session, reason="nightly rate repair")
        assert sorted(session.scalars(select(Project.name))) == ["a", "b"]
        assert session.get(Project, PROJECT_B).name == "b"
        clear_audit_context(session)
        session.expunge_all()
        with pytest.raises(UnscopedWorkspaceStatementError):
            session.execute(select(Project.name))


def test_a_declaration_needs_a_reason_and_an_unbound_session(
    engine: Engine, strict_session: type[Session]
) -> None:
    with strict_session(bind=engine) as session:
        with pytest.raises(ValueError, match="reason"):
            declare_all_workspaces(session, reason="  ")
        bind_audit_context(session, actor_id="actor", workspace_id=WORKSPACE_A)
        with pytest.raises(ValueError, match="bound"):
            declare_all_workspaces(session, reason="script")
        assert session.scalars(select(Project.name)).all() == ["a"]


def test_async_sessions_fail_closed_too() -> None:
    class ScopedSession(Session):
        pass

    listener = install_workspace_statement_scope(
        ScopedSession, models=Base, require_workspace=True
    )

    async def scenario() -> None:
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.run_sync(_seed)
            async with AsyncSession(engine, sync_session_class=ScopedSession) as db:
                with pytest.raises(UnscopedWorkspaceStatementError):
                    await db.execute(select(Project))
                bind_audit_context(db, actor_id="actor", workspace_id=WORKSPACE_B)
                assert (await db.scalars(select(Project.name))).all() == ["b"]
        finally:
            await engine.dispose()

    try:
        asyncio.run(scenario())
    finally:
        remove_workspace_statement_scope(listener, ScopedSession)
