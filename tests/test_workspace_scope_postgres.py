"""PostgreSQL proof of the workspace statement scope and the parent rules.

The same rules as the SQLite modules, through asyncpg and an
``AsyncSession`` as the applications run them: PostgreSQL enforces the
foreign keys SQLite ignores, renders the aliased joins itself, and caches
compiled statements across workspaces. The test is skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
role may CREATE DATABASE; asyncpg is in the locked ``test`` extra::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_workspace_scope_postgres.py

Each test works in a scratch database that it creates and drops. In CI the
``postgres-release-gate`` job sets the URL and fails if a test is skipped.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator, Iterator
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import delete, make_url, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from inator_backend_kit.audit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    WorkspaceAuditConfig,
    bind_audit_context,
    install_workspace_audit_guard,
    install_workspace_statement_scope,
    remove_workspace_audit_guard,
    remove_workspace_statement_scope,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import (
    Assignment,
    Base,
    Project,
    Task,
    Workspace,
    seed_rows,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
    ),
    pytest.mark.asyncio,
]

WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()
PROJECT_A = uuid7()
PROJECT_B = uuid7()
TASK_A = uuid7()


class ScopedSession(Session):
    pass


@pytest.fixture(autouse=True, scope="module")
def installed() -> Iterator[None]:
    scope = install_workspace_statement_scope(ScopedSession, models=Base)
    guard = install_workspace_audit_guard(
        ScopedSession,
        config=WorkspaceAuditConfig(
            follow_foreign_keys=True, single_workspace_fallback=True
        ),
    )
    try:
        yield
    finally:
        remove_workspace_audit_guard(guard, ScopedSession)
        remove_workspace_statement_scope(scope, ScopedSession)


async def _scratch_engine(*workspace_ids: UUID) -> AsyncIterator[AsyncEngine]:
    server = create_async_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    name = f"workspace_scope_{secrets.token_hex(6)}"
    try:
        async with server.connect() as connection:
            await connection.execute(text(f'CREATE DATABASE "{name}"'))
        engine = create_async_engine(make_url(POSTGRES_URL).set(database=name))
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.execute(
                    seed_rows(
                        Workspace,
                        *({"id": id_, "name": "w"} for id_ in workspace_ids),
                    )
                )
                if WORKSPACE_B in workspace_ids:
                    await _seed_two_workspaces(connection)
            yield engine
        finally:
            await engine.dispose()
            async with server.connect() as connection:
                await connection.execute(
                    text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        await server.dispose()


async def _seed_two_workspaces(connection) -> None:
    await connection.execute(
        seed_rows(
            Project,
            {"id": PROJECT_A, "workspace_id": WORKSPACE_A, "name": "a"},
            {"id": PROJECT_B, "workspace_id": WORKSPACE_B, "name": "b"},
        )
    )
    # Two cross-linked tasks, as a schema without composite keys allows.
    await connection.execute(
        seed_rows(
            Task,
            {
                "id": TASK_A,
                "workspace_id": WORKSPACE_A,
                "project_id": PROJECT_A,
                "title": "a",
            },
            {"workspace_id": WORKSPACE_A, "project_id": PROJECT_B, "title": "a-on-b"},
            {"workspace_id": WORKSPACE_B, "project_id": PROJECT_A, "title": "b-on-a"},
            {"workspace_id": WORKSPACE_B, "project_id": PROJECT_B, "title": "b"},
        )
    )


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    async for engine in _scratch_engine(WORKSPACE_A, WORKSPACE_B):
        yield engine


def _session(engine: AsyncEngine, workspace_id: UUID | None = WORKSPACE_A) -> AsyncSession:
    session = AsyncSession(engine, sync_session_class=ScopedSession)
    if workspace_id is not None:
        bind_audit_context(session, actor_id="actor", workspace_id=workspace_id)
    return session


async def _all(engine: AsyncEngine, column) -> list[str]:
    async with engine.connect() as connection:
        return sorted((await connection.execute(select(column))).scalars())


# Statement scope.


async def test_select_get_and_joins_see_only_the_bound_workspace(
    engine: AsyncEngine,
) -> None:
    async with _session(engine) as session:
        assert (await session.scalars(select(Project.name))).all() == ["a"]
        assert await session.get(Project, PROJECT_B) is None
        rows = await session.execute(select(Task.title, Project.name).join(Task.project))
        assert [tuple(row) for row in rows] == [("a", "a")]


async def test_aliased_joins_and_self_joins_are_filtered(engine: AsyncEngine) -> None:
    other = aliased(Project)
    async with _session(engine) as session:
        rows = await session.execute(
            select(Task.title, other.name).join(other, Task.project_id == other.id)
        )
        assert [tuple(row) for row in rows] == [("a", "a")]
        rows = await session.execute(
            select(Project.name, other.name).join(other, other.name != Project.name)
        )
        assert rows.all() == []


@pytest.mark.parametrize("loader", [selectinload, joinedload])
async def test_eager_relationship_loads_are_filtered(
    engine: AsyncEngine, loader
) -> None:
    async with _session(engine) as session:
        projects = (
            (await session.scalars(select(Project).options(loader(Project.tasks))))
            .unique()
            .all()
        )
        assert [project.name for project in projects] == ["a"]
        assert [task.title for task in projects[0].tasks] == ["a"]


async def test_bulk_update_and_delete_touch_only_the_bound_workspace(
    engine: AsyncEngine,
) -> None:
    async with _session(engine) as session:
        await session.execute(update(Project).values(name="renamed"))
        await session.execute(delete(Task))
        await session.commit()
    assert await _all(engine, Project.name) == ["b", "renamed"]
    assert await _all(engine, Task.title) == ["b", "b-on-a"]


async def test_include_all_workspaces_and_unbound_sessions_see_everything(
    engine: AsyncEngine,
) -> None:
    async with _session(engine) as session:
        names = await session.scalars(
            select(Project.name).execution_options(
                **{INCLUDE_ALL_WORKSPACES_OPTION: True}
            )
        )
        assert sorted(names) == ["a", "b"]
    async with _session(engine, None) as session:
        assert sorted(await session.scalars(select(Project.name))) == ["a", "b"]


async def test_a_cached_statement_takes_each_executions_workspace(
    engine: AsyncEngine,
) -> None:
    other = aliased(Project)
    statement = select(Task.title, other.name).join(other, Task.project_id == other.id)
    for workspace_id, expected in ((WORKSPACE_A, ("a", "a")), (WORKSPACE_B, ("b", "b"))):
        async with _session(engine, workspace_id) as session:
            assert [tuple(row) for row in await session.execute(statement)] == [expected]


# Parent rules of the guard.


async def test_child_of_another_workspaces_parent_is_refused(
    engine: AsyncEngine,
) -> None:
    async with _session(engine) as session:
        session.add(Task(project_id=PROJECT_B, title="t"))
        with pytest.raises(ValueError, match="another workspace"):
            await session.flush()


async def test_unbound_child_takes_its_parents_workspace(engine: AsyncEngine) -> None:
    async with _session(engine, None) as session:
        task = Task(project_id=PROJECT_B, title="t")
        session.add(task)
        await session.flush()
        assert task.workspace_id == WORKSPACE_B


async def test_unbound_child_with_parents_in_two_workspaces_is_refused(
    engine: AsyncEngine,
) -> None:
    async with _session(engine, None) as session:
        session.add(Assignment(task_id=TASK_A, project_id=PROJECT_B))
        with pytest.raises(ValueError, match="different workspaces"):
            await session.flush()


async def test_single_workspace_fallback() -> None:
    async for engine in _scratch_engine(WORKSPACE_A):
        async with _session(engine, None) as session:
            project = Project(name="p")
            session.add(project)
            await session.flush()
            assert project.workspace_id == WORKSPACE_A
        async with engine.begin() as connection:
            await connection.execute(seed_rows(Workspace, {"id": WORKSPACE_B, "name": "w"}))
        async with _session(engine, None) as session:
            session.add(Project(name="q"))
            with pytest.raises(ValueError, match="no unambiguous workspace"):
                await session.flush()
