from __future__ import annotations

from textwrap import dedent

import pytest

from inator_backend_kit.architecture_testing import (
    ArchitectureViolation,
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    assert_no_architecture_violations,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundary_violations,
)


def _write(path, source: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(source), encoding="utf-8")


def test_import_boundary_allows_pure_dependencies_and_relative_imports(
    tmp_path,
) -> None:
    _write(
        tmp_path / "notes.py",
        """
        from .errors import NoteError
        from app.contracts.notes import NoteOut
        from app.domain.notes import Note
        from app.ports.notes import NoteRepository
        from sqlalchemy import select
        """,
    )

    assert (
        find_import_boundary_violations(
            tmp_path,
            policy=ImportBoundaryPolicy(
                package="app.application",
                forbidden_prefixes=("fastapi", "starlette", "app.transport"),
                allowed_application_prefixes=(
                    "app.application",
                    "app.contracts",
                    "app.domain",
                    "app.ports",
                ),
            ),
        )
        == ()
    )


@pytest.mark.parametrize(
    "source",
    (
        "import fastapi",
        "from app import transport",
        "from app.transport.http import notes",
        "__import__('fast' + 'api')",
        "import importlib as runtime\nruntime.import_module('starlette.responses')",
        "from importlib import import_module as load\nload('app.transport.http')",
        "import importlib\nload = getattr(importlib, 'import_' + 'module')\nload('fastapi')",
        "getattr(__builtins__, '__import__')('fastapi')",
        "__builtins__['__import__']('fastapi')",
        "def load():\n    importer = __import__\n    return importer('fastapi')",
        "def load():\n    importer = getattr(__builtins__, '__import__')\n    return importer('fastapi')",
        "exec('import fastapi')",
        "eval(\"__import__('starlette')\")",
    ),
)
def test_import_boundary_rejects_static_and_reflective_bypasses(
    tmp_path, source
) -> None:
    _write(tmp_path / "probe.py", source)
    violations = find_import_boundary_violations(
        tmp_path,
        policy=ImportBoundaryPolicy(
            package="app.application",
            forbidden_prefixes=("fastapi", "starlette", "app.transport"),
            allowed_application_prefixes=(
                "app.application",
                "app.contracts",
                "app.domain",
                "app.ports",
            ),
        ),
    )
    assert violations


def test_import_boundary_scope_shadow_cannot_suppress_real_dynamic_import(
    tmp_path,
) -> None:
    _write(
        tmp_path / "probe.py",
        """
        def harmless():
            __import__ = print
            return __import__('hello')

        def load():
            importer = __import__
            return importer('fastapi')
        """,
    )

    violations = find_import_boundary_violations(
        tmp_path,
        policy=ImportBoundaryPolicy(package="app.application"),
    )

    assert any(
        violation.rule == "dynamic-import" and violation.line == 8
        for violation in violations
    )


def test_import_boundary_rejects_wildcard_imports_even_from_allowed_module(
    tmp_path,
) -> None:
    _write(tmp_path / "probe.py", "from app.domain.notes import *")

    violations = find_import_boundary_violations(
        tmp_path,
        policy=ImportBoundaryPolicy(
            package="app.application",
            allowed_application_prefixes=("app.application", "app.domain"),
        ),
    )

    assert any(violation.rule == "wildcard-import" for violation in violations)


def test_internal_import_cycle_scanner_reports_scc_and_honors_ignore(tmp_path) -> None:
    _write(tmp_path / "__init__.py", "")
    _write(tmp_path / "application" / "__init__.py", "")
    _write(tmp_path / "application" / "a.py", "from . import b")
    _write(tmp_path / "application" / "b.py", "from . import a")
    _write(tmp_path / "compat" / "__init__.py", "from . import facade")
    _write(tmp_path / "compat" / "facade.py", "from . import facade")

    violations = find_import_cycle_violations(
        tmp_path,
        policy=ImportCyclePolicy(
            package="app",
            include_prefixes=("app.application", "app.compat"),
            ignore_prefixes=("app.compat",),
        ),
    )

    assert len(violations) == 1
    assert violations[0].rule == "import-cycle"
    assert "app.application.a" in violations[0].message
    assert "app.application.b" in violations[0].message


def test_route_adapter_accepts_one_awaited_application_call(tmp_path) -> None:
    _write(
        tmp_path / "notes.py",
        """
        from fastapi import APIRouter
        from app.application import notes as commands
        router = APIRouter()

        @router.post('')
        async def create_note(payload, context, uow):
            return await commands.create_note(payload, context=context, uow=uow)
        """,
    )

    assert (
        find_route_adapter_violations(
            tmp_path,
            policy=RouteAdapterPolicy(
                package="app.transport.http",
                delegate_prefixes=("app.application",),
            ),
        )
        == ()
    )


@pytest.mark.parametrize(
    "source",
    (
        """
        from fastapi import APIRouter
        from app.application import notes as commands
        router = APIRouter()
        @router.post('')
        async def create_note(payload, db):
            await db.execute('SELECT 1')
            return await commands.create_note(payload)
        """,
        """
        from fastapi import APIRouter
        from app.application import notes as commands
        router = APIRouter()
        @router.post('')
        async def create_note(payload, commands):
            return await commands.create_note(payload)
        """,
        """
        from fastapi import APIRouter
        from app.application.notes import *
        router = APIRouter()
        @router.post('')
        async def create_note(payload):
            return await create_note(payload)
        """,
        """
        import importlib
        from fastapi import APIRouter
        from app.application import notes as commands
        db = importlib.import_module('db.models')
        router = APIRouter()
        @router.post('')
        async def create_note(payload):
            return await commands.create_note(payload)
        """,
        """
        from fastapi import APIRouter
        from app.application import notes as commands
        router = APIRouter()
        def helper():
            return None
        @router.post('')
        async def create_note(payload):
            return await commands.create_note(payload)
        """,
    ),
)
def test_route_adapter_rejects_persistence_shadowing_wildcards_and_helpers(
    tmp_path,
    source,
) -> None:
    _write(tmp_path / "notes.py", source)
    violations = find_route_adapter_violations(
        tmp_path,
        policy=RouteAdapterPolicy(
            package="app.transport.http",
            delegate_prefixes=("app.application",),
        ),
    )
    assert violations


def test_transaction_boundary_is_deterministic_and_configurable(tmp_path) -> None:
    _write(
        tmp_path / "application" / "notes.py",
        "async def run(uow):\n    await uow.commit()",
    )
    _write(
        tmp_path / "infrastructure" / "notes.py",
        "async def run(session):\n    await session.commit()",
    )
    _write(
        tmp_path / "queries" / "notes.py",
        "async def run(session, source_control):\n"
        "    await session.flush()\n"
        "    await source_control.commit()",
    )

    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=("application/**/*.py",),
    )
    custom = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=("application/**/*.py",),
        methods=("flush",),
    )
    scoped = find_transaction_boundary_violations(
        tmp_path / "queries",
        allowed_relative_globs=(),
        receiver_names=("session", "uow"),
    )

    assert [violation.path for violation in violations] == [
        "infrastructure/notes.py",
        "queries/notes.py",
    ]
    assert [violation.path for violation in custom] == ["queries/notes.py"]
    assert scoped == ()


def test_transaction_boundary_rejects_assigned_and_reflective_calls_by_scope(
    tmp_path,
) -> None:
    _write(
        tmp_path / "commands.py",
        """
        async def mutate(db, session):
            finish = db.commit
            await finish()
            method = 'roll' + 'back'
            await getattr(session, method)()

        async def provider(source_control):
            finish = source_control.commit
            await finish()
        """,
    )

    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=(),
        receiver_names=("db", "session", "uow"),
    )

    assert [(violation.line, violation.message) for violation in violations] == [
        (4, "calls transaction method 'commit' outside an allowed module"),
        (6, "calls transaction method 'rollback' outside an allowed module"),
    ]


def test_transaction_boundary_inherits_module_aliases_and_resolves_getattr_alias(
    tmp_path,
) -> None:
    _write(
        tmp_path / "commands.py",
        """
        module_finish = db.commit

        async def inherited():
            await module_finish()

        async def reflective(db):
            attribute = getattr
            finish = attribute(db, 'commit')
            await finish()
        """,
    )

    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=(),
        receiver_names=("db", "session", "uow"),
    )

    assert [(violation.line, violation.message) for violation in violations] == [
        (5, "calls transaction method 'commit' outside an allowed module"),
        (10, "calls transaction method 'commit' outside an allowed module"),
    ]


def test_transaction_boundary_rejects_deep_reflection_and_unpacking(tmp_path) -> None:
    _write(
        tmp_path / "commands.py",
        """
        from builtins import getattr as reflect

        async def mutate(session):
            await session.__getattribute__('commit')()
            await vars(type(session))['rollback'](session)
            await reflect(session, 'begin')()
            (finish,) = (session.commit,)
            await finish()
        """,
    )

    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=(),
    )

    assert [(violation.line, violation.message) for violation in violations] == [
        (5, "calls transaction method 'commit' outside an allowed module"),
        (6, "calls transaction method 'rollback' outside an allowed module"),
        (7, "calls transaction method 'begin' outside an allowed module"),
        (9, "calls transaction method 'commit' outside an allowed module"),
    ]


def test_transaction_boundary_allows_only_exact_lexical_owners(tmp_path) -> None:
    _write(
        tmp_path / "application" / "notes.py",
        """
        async def create_note(db):
            finish = db.commit
            await finish()

        async def helper(db):
            finish = db.commit
            await finish()

        class Worker:
            async def finalize(self, db):
                await getattr(db, "commit")()

            async def helper(self, db):
                await db.rollback()
        """,
    )

    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=(),
        allowed_function_globs=(
            "application/notes.py:create_note",
            "application/notes.py:Worker.finalize",
        ),
        receiver_names=("db", "session", "uow"),
    )

    assert [(violation.line, violation.message) for violation in violations] == [
        (8, "calls transaction method 'commit' outside an allowed module"),
        (15, "calls transaction method 'rollback' outside an allowed module"),
    ]


def test_assertion_report_is_stable_and_readable() -> None:
    violations = (
        ArchitectureViolation("z.py", 2, "rule-z", "last"),
        ArchitectureViolation("a.py", 1, "rule-a", "first"),
    )
    with pytest.raises(AssertionError) as error:
        assert_no_architecture_violations(violations)

    assert str(error.value) == (
        "Architecture violations:\n- a.py:1: rule-a: first\n- z.py:2: rule-z: last"
    )
