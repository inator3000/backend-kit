from __future__ import annotations

from textwrap import dedent

import pytest

from inator_backend_kit.architecture_testing import (
    ArchitectureViolation,
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    TransactionBoundary,
    assert_no_architecture_violations,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundaries,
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


@pytest.mark.parametrize(
    (
        "source",
        "receiver_names",
        "allowed_function_globs",
        "expected",
    ),
    (
        pytest.param(
            """
            async def f(session):
                method = 'commit'
                await getattr(session, method)()
                method = 'harmless'
            """,
            None,
            (),
            (4, "f", "session", "commit"),
            id="flow-sensitive-constant",
        ),
        pytest.param(
            """
            async def f(session, source_control):
                finish = session.commit
                await finish()
                finish = source_control.commit
            """,
            ("session", "db", "uow"),
            (),
            (4, "f", "session", "commit"),
            id="flow-sensitive-legacy-receiver",
        ),
        pytest.param(
            """
            async def f(session):
                await (finish := session.commit)()
            """,
            None,
            (),
            (3, "f", "session", "commit"),
            id="walrus-alias",
        ),
        pytest.param(
            """
            async def f(session):
                methods = (session.commit,)
                (finish,) = methods
                await finish()
            """,
            None,
            (),
            (5, "f", "session", "commit"),
            id="intermediate-unpacking",
        ),
        pytest.param(
            """
            import builtins
            runtime = builtins
            async def f(session):
                await runtime.getattr(session, 'commit')()
            """,
            None,
            (),
            (5, "f", "session", "commit"),
            id="assigned-builtins-module",
        ),
        pytest.param(
            """
            from builtins import vars as fields, type as kind
            async def f(session):
                await fields(kind(session))['rollback'](session)
            """,
            None,
            (),
            (4, "f", "session", "rollback"),
            id="imported-builtins-members",
        ),
        pytest.param(
            """
            async def outer(session):
                finish = session.commit
                async def inner():
                    [None for finish in ()]
                    await finish()
            """,
            None,
            (),
            (6, "outer.inner", "session", "commit"),
            id="comprehension-scope",
        ),
        pytest.param(
            """
            finish = session.commit
            class Worker:
                finish = harmless
                async def run(self):
                    await finish()
            """,
            None,
            (),
            (6, "Worker.run", "session", "commit"),
            id="method-skips-class-closure",
        ),
        pytest.param(
            """
            finish = session.commit
            async def outer():
                finish = harmless
                async def inner():
                    global finish
                    await finish()
            """,
            None,
            (),
            (7, "outer.inner", "session", "commit"),
            id="global-jumps-to-module",
        ),
        pytest.param(
            """
            def owner(value=session.commit()):
                return value
            """,
            None,
            ("probe.py:owner",),
            (2, "<module>", "session", "commit"),
            id="default-owned-by-enclosing-scope",
        ),
        pytest.param(
            """
            @session.commit()
            def owner():
                return None
            """,
            None,
            ("probe.py:owner",),
            (2, "<module>", "session", "commit"),
            id="decorator-owned-by-enclosing-scope",
        ),
        pytest.param(
            """
            async def f(session):
                await type(session).commit(session)
            """,
            ("session", "db", "uow"),
            (),
            (3, "f", "session", "commit"),
            id="descriptor-call",
        ),
        pytest.param(
            """
            async def f(session):
                await session.__getattribute__('commit').__call__()
            """,
            None,
            (),
            (3, "f", "session", "commit"),
            id="explicit-dunder-call",
        ),
    ),
)
def test_transaction_boundary_rejects_exact_flow_and_scope_bypass_corpus(
    tmp_path,
    source,
    receiver_names,
    allowed_function_globs,
    expected,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    boundaries = find_transaction_boundaries(
        path,
        receiver_names=receiver_names,
    )
    violations = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=(),
        allowed_function_globs=allowed_function_globs,
        receiver_names=receiver_names,
    )

    assert [
        (
            boundary.line,
            boundary.caller,
            boundary.receiver,
            boundary.method,
        )
        for boundary in boundaries
    ] == [expected]
    assert [(violation.line, violation.rule) for violation in violations] == [
        (expected[0], "transaction-boundary")
    ]


@pytest.mark.parametrize(
    "source",
    (
        pytest.param(
            """
            async def f(session):
                finish = session.commit
                finish = harmless
                await finish()
            """,
            id="stale-alias",
        ),
        pytest.param(
            """
            import builtins as runtime
            async def f(session, runtime):
                await runtime.getattr(session, 'commit')()
            """,
            id="builtins-module-parameter-shadow",
        ),
        pytest.param(
            """
            async def f(session, vars, type):
                await vars(type(session))['rollback'](session)
            """,
            id="vars-type-parameter-shadow",
        ),
        pytest.param(
            """
            async def f(session, getattr):
                await getattr(session, 'commit')()
            """,
            id="getattr-parameter-shadow",
        ),
        pytest.param(
            """
            finish = session.commit
            async def f():
                async def finish():
                    return None
                await finish()
            """,
            id="nested-definition-binding-shadow",
        ),
        pytest.param(
            """
            finish = harmless
            class Worker:
                finish()
            finish = session.commit
            """,
            id="class-body-keeps-definition-time-binding",
        ),
    ),
)
def test_transaction_boundary_accepts_exact_shadowing_corpus(tmp_path, source) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert find_transaction_boundaries(path) == ()
    assert (
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=(),
        )
        == ()
    )


def test_transaction_boundary_inventory_retains_same_line_calls_and_exact_fields(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "async def mutate(session):\n"
        "    await session.commit(); await session.commit()\n",
    )

    boundaries = find_transaction_boundaries(path)

    assert boundaries == (
        TransactionBoundary("probe.py", 2, 10, "mutate", "session", "commit"),
        TransactionBoundary("probe.py", 2, 34, "mutate", "session", "commit"),
    )
    assert list(reversed(boundaries)) > list(boundaries)
    assert (
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=(),
            allowed_function_globs=("probe.py:mutate",),
        )
        == ()
    )


def test_transaction_boundary_flow_merge_is_conservative(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def mutate(session, enabled):
            finish = harmless
            if enabled:
                finish = session.commit
            await finish()
        """,
    )

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(6, "session", "commit")]


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        pytest.param(
            """
            async def outer(session):
                async def inner():
                    await finish()
                finish = session.commit
                await inner()
            """,
            (4, "outer.inner"),
            id="closure-binding-after-definition",
        ),
        pytest.param(
            """
            async def f():
                await finish()
            finish = session.commit
            """,
            (3, "f"),
            id="global-binding-after-definition",
        ),
        pytest.param(
            """
            class Worker:
                async def run(self):
                    await finish()
            finish = session.commit
            """,
            (4, "Worker.run"),
            id="method-global-binding-after-class",
        ),
        pytest.param(
            """
            finish = harmless
            runner = lambda: finish()
            finish = session.commit
            """,
            (3, "<lambda>"),
            id="lambda-global-binding-after-definition",
        ),
    ),
)
def test_transaction_boundary_closure_summary_includes_later_bindings(
    tmp_path,
    source,
    expected,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    boundaries = find_transaction_boundaries(path)

    assert [(boundary.line, boundary.caller) for boundary in boundaries] == [expected]
    assert boundaries[0].receiver == "session"
    assert boundaries[0].method == "commit"


@pytest.mark.parametrize(
    ("source", "expected_line"),
    (
        pytest.param(
            """
            async def f(session, items):
                finish = harmless
                for item in items:
                    await finish()
                    finish = session.commit
            """,
            5,
            id="later-loop-iteration",
        ),
        pytest.param(
            """
            async def f(session):
                finish = harmless
                try:
                    finish = session.commit
                    await operation()
                    finish = harmless
                except Error:
                    await finish()
            """,
            9,
            id="partial-try-state",
        ),
    ),
)
def test_transaction_boundary_loops_and_handlers_merge_all_reachable_states(
    tmp_path,
    source,
    expected_line,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(expected_line, "session", "commit")]


@pytest.mark.parametrize(
    ("source", "expected"),
    (
        pytest.param(
            """
            def f(session, items):
                finish = harmless
                pending = (finish() for _ in items)
                finish = session.commit
                next(pending)
            """,
            ((4, "session", "commit"),),
            id="generator-late-binding-at-next",
        ),
        pytest.param(
            """
            def f(session, items):
                finish = session.commit
                pending = (finish() for _ in items)
                finish = harmless
                next(pending)
            """,
            (),
            id="generator-rebinding-before-next",
        ),
        pytest.param(
            """
            async def f(session, items):
                finish = harmless
                pending = (finish() async for _ in items)
                finish = session.commit
                await anext(pending)
            """,
            ((4, "session", "commit"),),
            id="async-generator-late-binding-at-anext",
        ),
        pytest.param(
            """
            async def f(session, items):
                finish = session.commit
                pending = (finish() async for _ in items)
                finish = harmless
                await anext(pending)
            """,
            (),
            id="async-generator-rebinding-before-anext",
        ),
        pytest.param(
            """
            def f(session):
                finish = harmless
                def pending():
                    yield finish()
                iterator = pending()
                finish = session.commit
                iterator.__next__()
            """,
            ((5, "session", "commit"),),
            id="generator-function-late-binding-at-dunder-next",
        ),
        pytest.param(
            """
            async def f(session):
                finish = session.commit
                async def pending():
                    yield finish()
                iterator = pending()
                finish = harmless
                await iterator.__anext__()
            """,
            (),
            id="async-generator-function-rebinding-before-dunder-anext",
        ),
        pytest.param(
            """
            def f(session, items):
                finish = session.commit
                [finish() for _ in items]
                finish = harmless
            """,
            ((4, "session", "commit"),),
            id="list-comprehension-remains-eager",
        ),
        pytest.param(
            """
            def f(session, items):
                finish = harmless
                {finish() for _ in items}
                finish = session.commit
            """,
            (),
            id="set-comprehension-remains-eager",
        ),
        pytest.param(
            """
            def f(session, items):
                finish = harmless
                {item: finish() for item in items}
                finish = session.commit
            """,
            (),
            id="dict-comprehension-remains-eager",
        ),
    ),
)
def test_transaction_boundary_models_lazy_and_eager_comprehensions(
    tmp_path,
    source,
    expected,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert (
        tuple(
            (boundary.line, boundary.receiver, boundary.method)
            for boundary in find_transaction_boundaries(path)
        )
        == expected
    )


def test_transaction_boundary_resumes_generator_on_later_loop_iterations(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def f(session, items):
            finish = harmless
            pending = (finish() for _ in items)
            for _ in pending:
                finish = session.commit
        """,
    )

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(4, "session", "commit")]


@pytest.mark.parametrize(
    "source",
    (
        pytest.param(
            """
            async def f(session):
                return
                await session.commit()
            """,
            id="return",
        ),
        pytest.param(
            """
            async def f(session):
                raise Error
                await session.commit()
            """,
            id="raise",
        ),
        pytest.param(
            """
            async def f(session, items):
                for _ in items:
                    break
                    await session.commit()
            """,
            id="break",
        ),
        pytest.param(
            """
            async def f(session, items):
                for _ in items:
                    continue
                    await session.commit()
            """,
            id="continue",
        ),
    ),
)
def test_transaction_boundary_stops_at_abrupt_control_transfer(
    tmp_path,
    source,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert find_transaction_boundaries(path) == ()


def test_transaction_boundary_loop_else_excludes_break_state(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def f(session, items):
            finish = harmless
            for _ in items:
                finish = session.commit
                break
            else:
                await finish()
            await finish()
        """,
    )

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(9, "session", "commit")]


@pytest.mark.parametrize(
    ("source", "expected_line"),
    (
        pytest.param(
            """
            async def f(session):
                finish = harmless
                try:
                    finish = session.commit
                    return
                finally:
                    await finish()
            """,
            8,
            id="finally-sees-return-state",
        ),
        pytest.param(
            """
            async def f(session):
                finish = harmless
                try:
                    (finish := session.commit, operation(), finish := harmless)
                except Error:
                    await finish()
            """,
            7,
            id="handler-sees-partial-expression-state",
        ),
        pytest.param(
            """
            async def f(session, value):
                finish = harmless
                match value:
                    case _ if (finish := session.commit) and False:
                        pass
                    case _:
                        await finish()
            """,
            8,
            id="later-case-sees-failed-guard-walrus",
        ),
    ),
)
def test_transaction_boundary_propagates_abrupt_and_partial_states(
    tmp_path,
    source,
    expected_line,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(expected_line, "session", "commit")]


def test_transaction_boundary_failed_guard_rebinding_avoids_stale_alias(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def f(session, value):
            finish = session.commit
            match value:
                case _ if (finish := harmless) and False:
                    pass
                case _:
                    await finish()
        """,
    )

    assert find_transaction_boundaries(path) == ()


def test_transaction_boundary_loop_fixed_point_has_no_silent_iteration_cap(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    aliases = "\n".join(f"    finish{index} = harmless" for index in range(1, 18))
    shifts = "\n".join(
        f"        finish{index} = finish{index - 1}" for index in range(17, 0, -1)
    )
    _write(
        path,
        "async def f(session, enabled):\n"
        "    finish0 = session.commit\n"
        f"{aliases}\n"
        "    while enabled:\n"
        f"{shifts}\n"
        "    await finish17()\n",
    )

    assert [
        (boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [("session", "commit")]


def test_transaction_boundary_loop_widening_retains_transaction_leaf(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def f(session, enabled):
            alias = session.commit
            while enabled:
                alias = (alias,)
            (finish,) = alias
            await finish()
        """,
    )

    assert [
        (boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [("session", "commit")]


@pytest.mark.parametrize(
    "expression",
    (
        "builtins.__dict__['getattr'](session, 'commit')()",
        "vars(builtins)['getattr'](session, 'commit')()",
        "type(session).__dict__.get('commit')(session)",
        "type(session).commit.__get__(session, type(session))()",
        "session.commit.__func__(session)",
    ),
)
def test_transaction_boundary_rejects_namespace_and_descriptor_reflection(
    tmp_path,
    expression,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        f"import builtins\n\nasync def f(session):\n    await {expression}\n",
    )

    assert [
        (boundary.line, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [(4, "session", "commit")]


@pytest.mark.parametrize(
    ("definition", "invocation"),
    (
        pytest.param(
            "def set_finish():\n        nonlocal finish\n"
            "        finish = session.commit",
            "set_finish()",
            id="sync-nonlocal-setter",
        ),
        pytest.param(
            "async def set_finish():\n        nonlocal finish\n"
            "        finish = session.commit",
            "await set_finish()",
            id="async-nonlocal-setter",
        ),
    ),
)
def test_transaction_boundary_called_nested_setter_propagates_nonlocal_mutation(
    tmp_path,
    definition,
    invocation,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "async def outer(session):\n"
        "    finish = harmless\n"
        f"    {definition}\n"
        f"    {invocation}\n"
        "    await finish()\n",
    )

    boundaries = find_transaction_boundaries(path)
    assert [(boundary.receiver, boundary.method) for boundary in boundaries] == [
        ("session", "commit")
    ]


def test_transaction_boundary_uncalled_nested_setter_does_not_mutate_closure(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """
        async def outer(session):
            finish = harmless
            def set_finish():
                nonlocal finish
                finish = session.commit
            await finish()
        """,
    )

    assert find_transaction_boundaries(path) == ()


@pytest.mark.parametrize(
    ("definition", "invocation"),
    (
        pytest.param(
            "def set_finish(session):\n    global finish\n    finish = session.commit",
            "set_finish(session)",
            id="sync-global-setter",
        ),
        pytest.param(
            "async def set_finish(session):\n    global finish\n"
            "    finish = session.commit",
            "await set_finish(session)",
            id="async-global-setter",
        ),
    ),
)
def test_transaction_boundary_called_setter_propagates_global_mutation(
    tmp_path,
    definition,
    invocation,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "finish = harmless\n"
        f"{definition}\n\n"
        "async def outer(session):\n"
        f"    {invocation}\n"
        "    await finish()\n",
    )

    boundaries = find_transaction_boundaries(path)
    assert [(boundary.receiver, boundary.method) for boundary in boundaries] == [
        ("session", "commit")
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
