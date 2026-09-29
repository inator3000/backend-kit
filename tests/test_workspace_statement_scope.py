"""ORM statements of a workspace-bound session see only that workspace."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

import pytest
from sqlalchemy import Engine, create_engine, delete, select, update
from sqlalchemy.orm import Session, aliased, joinedload, selectinload
from sqlalchemy.orm.util import LoaderCriteriaOption

from inator_backend_kit.audit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    WorkspaceAuditConfig,
    bind_audit_context,
    install_workspace_statement_scope,
    make_workspace_statement_scope,
    remove_workspace_statement_scope,
)
from inator_backend_kit.ids import uuid7
from workspace_scope_models import Base, Project, Tag, Task, Workspace, seed_rows

WORKSPACE_A = uuid7()
WORKSPACE_B = uuid7()
PROJECT_A = uuid7()
PROJECT_B = uuid7()


@pytest.fixture
def engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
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
        # Two cross-linked tasks, as a schema without composite keys allows.
        connection.execute(
            seed_rows(
                Task,
                {"workspace_id": WORKSPACE_A, "project_id": PROJECT_A, "title": "a"},
                {"workspace_id": WORKSPACE_A, "project_id": PROJECT_B, "title": "a-on-b"},
                {"workspace_id": WORKSPACE_B, "project_id": PROJECT_A, "title": "b-on-a"},
                {"workspace_id": WORKSPACE_B, "project_id": PROJECT_B, "title": "b"},
            )
        )
        connection.execute(
            seed_rows(
                Tag,
                {"workspace_id": WORKSPACE_A, "name": "a"},
                {"workspace_id": WORKSPACE_B, "name": "b"},
            )
        )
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
def scoped_session() -> Iterator[type[Session]]:
    yield from _installed(models=Base)


def _session_a(
    session_type: type[Session], engine: Engine, workspace_id: UUID = WORKSPACE_A
) -> Session:
    session = session_type(bind=engine)
    bind_audit_context(session, actor_id="actor", workspace_id=workspace_id)
    return session


def _all_names(engine: Engine, model: type[Base], column: str) -> list[str]:
    with engine.connect() as connection:
        return sorted(connection.execute(select(getattr(model, column))).scalars())


def test_select_and_get_see_only_the_bound_workspace(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with _session_a(scoped_session, engine) as session:
        assert session.scalars(select(Project.name)).all() == ["a"]
        assert session.get(Project, PROJECT_B) is None


def test_joins_filter_the_joined_entity(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with _session_a(scoped_session, engine) as session:
        rows = session.execute(
            select(Task.title, Project.name).join(Task.project).order_by(Task.title)
        ).all()
        assert [tuple(row) for row in rows] == [("a", "a")]


def test_aliases_are_filtered(engine: Engine, scoped_session: type[Session]) -> None:
    other = aliased(Project)
    with _session_a(scoped_session, engine) as session:
        assert session.scalars(select(other.name)).all() == ["a"]
        rows = session.execute(
            select(Task.title, other.name).join(other, Task.project_id == other.id)
        ).all()
        assert [tuple(row) for row in rows] == [("a", "a")]


def test_the_alias_of_a_self_join_is_filtered(
    engine: Engine, scoped_session: type[Session]
) -> None:
    other = aliased(Project)
    with _session_a(scoped_session, engine) as session:
        rows = session.execute(
            select(Project.name, other.name).join(other, other.name != Project.name)
        ).all()
        assert rows == []


def test_a_cached_statement_takes_each_executions_workspace(
    engine: Engine, scoped_session: type[Session]
) -> None:
    other = aliased(Project)
    statement = select(Task.title, other.name).join(
        other, Task.project_id == other.id
    )
    for workspace_id, expected in ((WORKSPACE_A, ("a", "a")), (WORKSPACE_B, ("b", "b"))):
        with _session_a(scoped_session, engine, workspace_id) as session:
            assert [tuple(row) for row in session.execute(statement)] == [expected]
            assert session.scalars(select(Project.name)).all() == [expected[1]]


@pytest.mark.parametrize("loader", [selectinload, joinedload])
def test_eager_relationship_loads_are_filtered(
    engine: Engine, scoped_session: type[Session], loader
) -> None:
    with _session_a(scoped_session, engine) as session:
        projects = (
            session.scalars(select(Project).options(loader(Project.tasks)))
            .unique()
            .all()
        )
        assert [project.name for project in projects] == ["a"]
        assert [task.title for task in projects[0].tasks] == ["a"]


def test_lazy_relationship_loads_are_filtered(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with _session_a(scoped_session, engine) as session:
        project = session.get(Project, PROJECT_A)
        assert project is not None
        assert [task.title for task in project.tasks] == ["a"]
        task = session.scalars(select(Task).where(Task.title == "a-on-b")).one()
        assert task.project is None


def test_bulk_update_and_delete_touch_only_the_bound_workspace(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with _session_a(scoped_session, engine) as session:
        session.execute(update(Project).values(name="renamed"))
        session.execute(delete(Task))
        session.commit()
    assert _all_names(engine, Project, "name") == ["b", "renamed"]
    assert _all_names(engine, Task, "title") == ["b", "b-on-a"]


def test_include_all_workspaces_lifts_the_scope(
    engine: Engine, scoped_session: type[Session]
) -> None:
    everything = {INCLUDE_ALL_WORKSPACES_OPTION: True}
    with _session_a(scoped_session, engine) as session:
        names = session.scalars(select(Project.name).execution_options(**everything))
        assert sorted(names) == ["a", "b"]
        session.execute(update(Project).values(name="x"), execution_options=everything)
        session.commit()
    assert _all_names(engine, Project, "name") == ["x", "x"]


def test_a_session_without_workspace_gets_no_criteria(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with scoped_session(bind=engine) as session:
        assert sorted(session.scalars(select(Project.name))) == ["a", "b"]


def test_models_outside_the_owned_mixin_are_not_scoped(
    engine: Engine, scoped_session: type[Session]
) -> None:
    with _session_a(scoped_session, engine) as session:
        assert sorted(session.scalars(select(Tag.name))) == ["a", "b"]


def test_owned_mixin_and_config_choose_what_is_scoped(engine: Engine) -> None:
    config = WorkspaceAuditConfig(workspace_info_key="tenant")
    for session_type in _installed(models=Base.registry, config=config, owned_mixin=Tag):
        with session_type(bind=engine) as session:
            session.info["tenant"] = WORKSPACE_B
            assert session.scalars(select(Tag.name)).all() == ["b"]
            assert sorted(session.scalars(select(Project.name))) == ["a", "b"]


def test_removed_scope_filters_nothing(engine: Engine) -> None:
    class ScopedSession(Session):
        pass

    listener = install_workspace_statement_scope(ScopedSession, models=Base)
    remove_workspace_statement_scope(listener, ScopedSession)
    with _session_a(ScopedSession, engine) as session:
        assert sorted(session.scalars(select(Project.name))) == ["a", "b"]


def test_models_must_be_a_registry_or_declarative_base() -> None:
    with pytest.raises(TypeError, match="registry or declarative base"):
        make_workspace_statement_scope(object)  # type: ignore[arg-type]


def test_a_sqlalchemy_without_the_per_entity_hook_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(LoaderCriteriaOption, "_resolve_where_criteria")
    with pytest.raises(RuntimeError, match="aliased entities"):
        make_workspace_statement_scope(Base)
