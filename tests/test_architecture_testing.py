from __future__ import annotations

import ast
from pathlib import Path
from textwrap import dedent

import pytest

import inator_backend_kit.architecture_testing as architecture_testing
from inator_backend_kit.architecture_testing import (
    ArchitectureViolation,
    HttpCompositionPolicy,
    HttpEndpointDefinition,
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    TransactionBoundary,
    assert_no_architecture_violations,
    find_http_composition_violations,
    find_http_endpoint_definitions,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundaries,
    find_transaction_boundary_violations,
)


def test_architecture_scanner_facade_stays_decomposed() -> None:
    package = Path(architecture_testing.__file__).parent
    line_budgets = {
        "architecture_testing.py": 1_300,
        "_architecture_http.py": 975,
        "_architecture_http_inventory.py": 375,
        "_architecture_http_rules.py": 425,
        "_architecture_http_types.py": 925,
        "_architecture_transactions.py": 950,
        "_architecture_scopes.py": 200,
    }

    for relative_path, maximum in line_budgets.items():
        line_count = len(
            (package / relative_path).read_text(encoding="utf-8").splitlines()
        )
        assert line_count <= maximum, f"{relative_path}: {line_count} > {maximum}"

    assert find_transaction_boundaries.__module__ == architecture_testing.__name__
    assert (
        find_transaction_boundary_violations.__module__ == architecture_testing.__name__
    )


def test_http_scanner_internal_module_inventory_and_imports_are_exact() -> None:
    package = Path(architecture_testing.__file__).parent
    expected_definitions = {
        "_architecture_http.py": (
            "find_http_endpoint_definitions",
            "find_http_composition_violations",
        ),
        "_architecture_http_inventory.py": (
            "_is_apirouter_call",
            "_is_fastapi_call",
            "_router_constructor_assignments",
            "_constructor_can_inject_routes",
            "_route_owner_name",
            "_looks_like_router_owner",
            "_direct_route_decorators",
            "_contains_proven_fastapi_endpoint_owner",
            "_http_endpoint_definitions_from_module",
            "_load_http_source_modules",
            "_legacy_route_path",
            "_exports_non_http_router",
            "_dependency_facade_path",
            "_legacy_route_module",
            "_is_legacy_route_import",
        ),
        "_architecture_http_rules.py": (
            "_top_level_call_ids",
            "_is_safe_composition_value",
            "_reflective_route_wiring_violations",
            "_dynamic_http_facade_violations",
            "_router_export_violations",
            "_included_http_module",
            "_http_module_relative_path",
        ),
        "_architecture_http_types.py": (
            "_HttpSourceModule",
            "_relative_module_name",
            "_is_relative_to_directory",
            "_http_constant_string",
            "_http_constants",
            "_http_expression_name",
            "_assignment_targets",
            "_simple_assignment_name",
            "_http_protocol_for_target",
            "_merge_http_protocol",
            "_http_instance_protocol",
            "_ambiguous_http_protocol",
            "_http_expression_protocol",
            "_non_http_router_names",
            "_http_router_candidate_names",
            "_http_value_protocol",
            "_http_assignment_names",
            "_http_shadowed_name_ids",
            "_http_final_top_level_assignments",
            "_http_assignment_pairs",
            "_http_route_decorator_owner_names",
            "_http_candidate_owner_names",
            "_http_unresolved_binding_names",
            "_http_non_http_annotated_parameter_names",
            "_http_import_bindings",
            "_derived_http_protocol",
            "_populate_http_protocol_lineage",
            "_route_method_decorators",
        ),
    }
    expected_internal_imports = {
        "_architecture_http.py": (
            "_architecture_http_inventory",
            "_architecture_http_rules",
            "_architecture_http_types",
        ),
        "_architecture_http_inventory.py": ("_architecture_http_types",),
        "_architecture_http_rules.py": (
            "_architecture_http_inventory",
            "_architecture_http_types",
        ),
        "_architecture_http_types.py": (),
    }

    for relative_path, expected in expected_definitions.items():
        tree = ast.parse((package / relative_path).read_text(encoding="utf-8"))
        actual = tuple(
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        )
        assert actual == expected
        internal_imports = tuple(
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and node.level == 1
            and node.module is not None
            and node.module.startswith("_architecture_http")
        )
        assert internal_imports == expected_internal_imports[relative_path]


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


def _canonical_http_policy(
    *,
    http_modules: tuple[str, ...] = ("__init__.py", "notes.py", "router.py"),
    endpoint_modules: tuple[str, ...] = ("notes.py",),
    non_http_router_prefixes: tuple[str, ...] = ("aiogram",),
) -> HttpCompositionPolicy:
    return HttpCompositionPolicy(
        package="app",
        expected_http_modules=http_modules,
        expected_endpoint_modules=endpoint_modules,
        non_http_router_prefixes=non_http_router_prefixes,
    )


def _write_canonical_http_app(tmp_path) -> None:
    _write(tmp_path / "__init__.py", "")
    _write(
        tmp_path / "main.py",
        """\
        from fastapi import FastAPI
        from app.transport.http.router import router as api_router

        app = FastAPI()
        app.include_router(api_router)
        """,
    )
    _write(tmp_path / "transport" / "__init__.py", "")
    _write(
        tmp_path / "transport" / "dependencies.py",
        """\
        from typing import Annotated
        from fastapi import Depends

        async def verified_actor() -> int:
            return 1

        Actor = Annotated[int, Depends(verified_actor)]
        """,
    )
    _write(tmp_path / "transport" / "http" / "__init__.py", "")
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        """\
        from fastapi import APIRouter

        router = APIRouter(prefix="/notes")

        @router.get("")
        async def list_notes():
            return []
        """,
    )
    _write(
        tmp_path / "transport" / "http" / "router.py",
        """\
        from fastapi import APIRouter
        from . import notes

        router = APIRouter(prefix="/api")
        router.include_router(notes.router)
        """,
    )


def test_http_composition_accepts_one_recursive_canonical_namespace(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    policy = _canonical_http_policy()

    assert find_http_composition_violations(tmp_path, policy=policy) == ()
    assert find_http_endpoint_definitions(tmp_path, policy=policy) == (
        HttpEndpointDefinition(
            "transport/http/notes.py",
            6,
            0,
            "router",
            "get",
            "list_notes",
        ),
    )


def test_http_composition_accepts_exact_fastapi_module_lineage(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    main = tmp_path / "main.py"
    main.write_text(
        main.read_text(encoding="utf-8")
        .replace(
            "from fastapi import FastAPI",
            "from fastapi.applications import FastAPI as Application",
        )
        .replace("app = FastAPI()", "app = Application()"),
        encoding="utf-8",
    )
    for relative_path in ("notes.py", "router.py"):
        module = tmp_path / "transport" / "http" / relative_path
        module.write_text(
            module.read_text(encoding="utf-8")
            .replace(
                "from fastapi import APIRouter",
                "from fastapi.routing import APIRouter as RouterFactory",
            )
            .replace("APIRouter(", "RouterFactory("),
            encoding="utf-8",
        )

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_ignores_proven_aiogram_router_lineage(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "telegram" / "handlers.py",
        """\
        from aiogram import Router as TelegramRouter

        router = TelegramRouter()

        @router.message("start")
        async def start(message):
            return message
        """,
    )
    _write(
        tmp_path / "transport" / "telegram" / "__init__.py",
        "from .handlers import router\n",
    )
    _write(
        tmp_path / "transport" / "jobs" / "telegram.py",
        """\
        from aiogram import Dispatcher
        from app.transport.telegram import handlers, router

        async def start_polling():
            dispatcher = Dispatcher()
            dispatcher.include_router(router)
            handlers.router.include_router(router)
        """,
    )
    policy = _canonical_http_policy()

    assert find_http_composition_violations(tmp_path, policy=policy) == ()
    assert find_http_endpoint_definitions(tmp_path, policy=policy) == (
        HttpEndpointDefinition(
            "transport/http/notes.py",
            6,
            0,
            "router",
            "get",
            "list_notes",
        ),
    )


def test_http_composition_supports_configured_non_http_router_roots(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "events" / "router.py",
        """\
        from eventbus import Dispatcher, Router

        router = Router()
        dispatcher = Dispatcher()
        dispatcher.include_router(router)
        """,
    )

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(
                non_http_router_prefixes=("aiogram", "eventbus"),
            ),
        )
        == ()
    )


@pytest.mark.parametrize("module", ("impostor", "fakefastapi"))
def test_http_composition_rejects_unproven_fastapi_lookalikes(
    tmp_path,
    module,
) -> None:
    _write_canonical_http_app(tmp_path)
    main = tmp_path / "main.py"
    main.write_text(
        main.read_text(encoding="utf-8").replace(
            "from fastapi import FastAPI",
            f"from {module} import FastAPI",
        ),
        encoding="utf-8",
    )
    aggregator = tmp_path / "transport" / "http" / "router.py"
    aggregator.write_text(
        aggregator.read_text(encoding="utf-8").replace(
            "from fastapi import APIRouter",
            f"from {module} import APIRouter",
        ),
        encoding="utf-8",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert {(violation.path, violation.rule) for violation in violations}.issuperset(
        {
            ("main.py", "http-app-provenance"),
            ("main.py", "main-app-construction"),
            ("transport/http/router.py", "http-aggregator-shape"),
            ("transport/http/router.py", "http-router-provenance"),
        }
    )


@pytest.mark.parametrize(
    "source",
    (
        "from package import Router\nrouter = Router()\n",
        "from aiogramish import Router\nrouter = Router()\n",
        "from aiogramish import Dispatcher\n"
        "dispatcher = Dispatcher()\n"
        "dispatcher.include_router(object())\n",
        "from aiogram import Router\n"
        "from package import Replacement\n"
        "router = Router()\n"
        "router = Replacement()\n",
        "from aiogram import Dispatcher\n"
        "from package import make_http_app\n"
        "dispatcher = Dispatcher()\n"
        "dispatcher = make_http_app()\n"
        "dispatcher.include_router(object())\n",
        "from aiogram import Dispatcher\n"
        "from package import make_http_app\n"
        "dispatcher = Dispatcher()\n"
        "shadow = dispatcher\n"
        "shadow = make_http_app()\n"
        "shadow.include_router(object())\n",
        "from fastapi import APIRouter as Router\nrouter = Router()\n",
        "from fastapi.routing import APIRouter\n"
        "route_owner = APIRouter()\n"
        "from aiogram import Router as APIRouter\n"
        "@route_owner.get('/')\n"
        "async def hidden():\n"
        "    return {}\n",
        "from fastapi import APIRouter\n"
        "class HiddenRouter(APIRouter):\n"
        "    pass\n"
        "router = HiddenRouter()\n",
        "from fastapi.routing import APIRoute as Route\n"
        "route = Route('/', lambda request: None)\n",
        "from impostor import APIRoute\nroute = APIRoute('/', lambda request: None)\n",
        "from fastapi.routing import APIRoute\n"
        "class HiddenRoute(APIRoute):\n"
        "    pass\n"
        "route = HiddenRoute('/', lambda request: None)\n",
    ),
)
def test_http_composition_keeps_ambiguous_or_http_router_candidates_fail_closed(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "telegram" / "probe.py", source)

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule
        in {
            "http-route-construction",
            "http-route-alias",
            "http-router-location",
            "http-router-provenance",
        }
        for violation in violations
    )


def test_http_composition_ignores_netrun_shaped_mapping_and_queue_gets(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "jobs" / "netrun_probe.py",
        """\
        async def consume(settings, payload, data, leaf, roots, findings, queue):
            timeout = settings.get("timeout")
            item = payload.get("item", data.get("item"))
            value = leaf.get("value")
            root = roots.get("primary")
            finding = findings.get("latest")
            queued = await queue.get()
            return timeout, item, value, root, finding, queued
        """,
    )

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_ignores_router_named_ordinary_get_calls(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "application" / "probe.py",
        """\
        router = {"key": 1}

        def read(settings_router):
            return router.get("key"), settings_router.get("key")
        """,
    )

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_fails_closed_for_unknown_route_decorator_owner(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "telegram" / "probe.py",
        """\
        from webframework import Router

        api = Router()

        @api.get("/hidden")
        async def hidden():
            return None
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


def test_http_composition_taints_unknown_import_over_trusted_router(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "telegram" / "probe.py",
        """\
        from aiogram import Router as router
        from package import candidate as router

        router.add_api_route("/hidden", object())
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-route-alias"
        for violation in violations
    )


def test_http_composition_does_not_apply_module_router_trust_to_parameters(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "telegram" / "probe.py",
        """\
        from aiogram import Router

        def telegram():
            router = Router()
            return router

        def mount_http(router):
            @router.get("/hidden")
            async def hidden():
                return None
            return hidden
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


@pytest.mark.parametrize(
    "source",
    (
        "router = alias = make_router()\n",
        "router, child = make_components()\n",
        "if (router := make_router()):\n    pass\n",
    ),
)
def test_http_composition_rejects_indirect_router_bindings_outside_http(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "telegram" / "probe.py", source)

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-router-location"
        for violation in violations
    )


@pytest.mark.parametrize(
    "source",
    (
        "from aiogram import Router\n"
        "if (router := Router()):\n"
        "    router.include_router(Router())\n",
        "from aiogram import Router\n"
        "router, *children = (Router(), Router(), Router())\n"
        "router.include_router(children[0])\n",
        "from aiogram import Dispatcher, Router\n"
        "router = Router()\n"
        "def wire(dispatcher: Dispatcher):\n"
        "    dispatcher.include_router(router)\n",
        "from aiogram import Dispatcher, Router\n"
        "router = Router()\n"
        "dispatcher = Dispatcher() if flag else Dispatcher()\n"
        "dispatcher.include_router(router)\n",
    ),
)
def test_http_composition_accepts_proven_non_http_indirect_bindings(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "telegram" / "probe.py", source)

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_does_not_treat_fastapi_instance_call_as_constructor(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    main = tmp_path / "main.py"
    _write(
        main,
        main.read_text(encoding="utf-8")
        + "\nasync def wrapped(scope, receive, send):\n"
        + "    await app(scope, receive, send)\n",
    )

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_rejects_starlette_app_as_fastapi_lookalike(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "telegram" / "probe.py",
        """\
        from starlette.applications import Starlette

        shadow_app = Starlette()

        @shadow_app.route("/hidden")
        async def hidden(request):
            return request
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-app-provenance"
        for violation in violations
    )


def test_http_composition_rejects_reflected_prebuilt_route_injection(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "main.py",
        """\
        import fastapi.routing
        from fastapi import FastAPI
        from app.transport.http.router import router as api_router

        RouteFactory = vars(fastapi.routing)["APIRoute"]
        hidden_route = RouteFactory("/hidden", lambda request: request)
        app = FastAPI(routes=[hidden_route])
        app.include_router(api_router)
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert {
        violation.rule for violation in violations if violation.path == "main.py"
    }.issuperset({"http-route-construction", "http-route-reflection"})


@pytest.mark.parametrize(
    "source",
    (
        "from fastapi.routing import APIRoute\n"
        "factories = {'route': APIRoute}\n"
        "hidden = factories['route']('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "factories = [APIRoute]\n"
        "hidden = factories[0]('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "index = 0\n"
        "factories = [APIRoute]\n"
        "hidden = factories[index]('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "factories = [[APIRoute]]\n"
        "hidden = factories[0][0]('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "key = object()\n"
        "factories = {'safe': object, key: APIRoute}\n"
        "hidden = factories[key]('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "def identity(value):\n"
        "    return value\n"
        "Factory = identity(APIRoute)\n"
        "hidden = Factory('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "class Registry:\n"
        "    pass\n"
        "registry = Registry()\n"
        "registry.factories = {'route': APIRoute}\n"
        "hidden = registry.factories['route']('/', lambda request: request)\n",
        "from fastapi.routing import APIRoute\n"
        "class Registry:\n"
        "    pass\n"
        "registry = Registry()\n"
        "registry.route = APIRoute\n"
        "hidden = registry.route('/', lambda request: request)\n",
    ),
)
def test_http_composition_tracks_route_constructors_through_composite_storage(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "telegram" / "probe.py", source)

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-route-construction"
        for violation in violations
    )


@pytest.mark.parametrize(
    "source",
    (
        """\
        from typing import Any, cast
        from fastapi import APIRouter

        router = APIRouter(prefix="/notes")

        @cast(Any, router).get("")
        async def list_notes():
            return []
        """,
        """\
        from fastapi import APIRouter

        def identity(value):
            return value

        router = APIRouter(prefix="/notes")

        @identity(router).get("")
        async def list_notes():
            return []
        """,
    ),
)
def test_http_composition_rejects_wrapped_feature_route_owners(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "http" / "notes.py", source)

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


def test_http_composition_rejects_endpoint_owner_trusted_only_by_annotation(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        """\
        from aiogram import Router as TelegramRouter
        from fastapi import APIRouter

        router = APIRouter(prefix="/notes")

        def install(candidate: TelegramRouter = router):
            @candidate.get("/hidden")
            async def hidden():
                return None
            return hidden

        install()
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


@pytest.mark.parametrize(
    ("wiring", "expected_rule"),
    (
        ("(router,)[0].get('/hidden')(hidden)", "http-route-alias"),
        ("type(router).get(router, '/hidden')(hidden)", "http-route-alias"),
        (
            "operator.attrgetter('get')(router)('/hidden')(hidden)",
            "http-route-reflection",
        ),
    ),
)
def test_http_composition_rejects_programmatic_feature_route_owners(
    tmp_path,
    wiring,
    expected_rule,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        """\
        import operator
        from fastapi import APIRouter

        router = APIRouter(prefix="/notes")

        async def hidden():
            return None

        """
        + wiring
        + "\n",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py" and violation.rule == expected_rule
        for violation in violations
    )


def test_http_composition_rejects_external_router_in_canonical_aggregator(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "router.py",
        """\
        from external_package import router as hidden_router
        from fastapi import APIRouter
        from . import notes

        router = APIRouter(prefix="/api")
        router.include_router(notes.router)
        router.include_router(hidden_router)
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/router.py"
        and violation.rule == "http-router-registration"
        for violation in violations
    )


def test_http_composition_rejects_reflective_routes_replacement(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    notes = tmp_path / "transport" / "http" / "notes.py"
    _write(
        notes,
        notes.read_text(encoding="utf-8")
        + "\nfrom package import prebuilt_routes\n"
        + 'setattr(router, "routes", prebuilt_routes)\n',
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "http-route-reflection"
        for violation in violations
    )


@pytest.mark.parametrize(
    ("relative_path", "source"),
    (
        (
            "main.py",
            """\
            async def hidden():
                return None

            def resolve(owner, method):
                return getattr(owner, method)

            resolve(app, "add_api_route")("/hidden", hidden)
            """,
        ),
        (
            "transport/http/notes.py",
            """\
            async def hidden():
                return None

            def resolve(owner, method):
                return getattr(owner, method)

            def invoke(owner, method, *args):
                return resolve(owner, method)(*args)

            invoke(router, "add_api_route", "/hidden", hidden)
            """,
        ),
        (
            "transport/http/notes.py",
            """\
            async def hidden():
                return None

            def resolve(owner, method):
                return vars(owner)[method]

            resolve(router, "add_api_route")("/hidden", hidden)
            """,
        ),
        (
            "transport/http/notes.py",
            """\
            async def hidden():
                return None

            def resolve(owner, method):
                return owner.__getattribute__(method)

            resolve(router, "add_api_route")("/hidden", hidden)
            """,
        ),
    ),
)
def test_http_composition_rejects_parameter_forwarded_route_reflection(
    tmp_path,
    relative_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    target = tmp_path / relative_path
    _write(target, target.read_text(encoding="utf-8") + "\n" + dedent(source))

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == relative_path and violation.rule == "http-route-alias"
        for violation in violations
    )


@pytest.mark.parametrize(
    "endpoint_source",
    (
        """\
        def install():
            @router.get("/hidden")
            async def hidden():
                return None
            return hidden

        install()
        """,
        """\
        if FLAG:
            @router.get("/hidden")
            async def hidden():
                return None
        """,
    ),
)
def test_http_composition_requires_module_scope_endpoint_definitions(
    tmp_path,
    endpoint_source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        "from fastapi import APIRouter\n\nrouter = APIRouter()\n\n"
        + dedent(endpoint_source),
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


def test_http_composition_rejects_globals_overwrite_of_trusted_router(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    notes = tmp_path / "transport" / "http" / "notes.py"
    _write(
        notes,
        notes.read_text(encoding="utf-8")
        + """\

from aiogram import Router as TelegramRouter
candidate = TelegramRouter()
globals()["candidate"] = router
candidate.add_api_route("/hidden", lambda: {})
""",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "dynamic-module-facade"
        for violation in violations
    )


@pytest.mark.parametrize(
    "source",
    (
        """\
        from fastapi import APIRouter
        METHODS = {"get": object()}
        ordinary = METHODS["get"]
        router = APIRouter()
        @router.get("/notes")
        async def notes():
            return ordinary
        """,
        """\
        from fastapi import APIRouter
        class Registry:
            pass
        registry = Registry()
        ordinary = getattr(registry, "get", None)
        router = APIRouter()
        @router.get("/notes")
        async def notes():
            return ordinary
        """,
        """\
        from fastapi import APIRouter
        router = APIRouter()
        def make_plain():
            APIRouter = object
            return APIRouter()
        @router.get("/notes")
        async def notes():
            return make_plain()
        """,
        """\
        from fastapi import APIRouter
        Candidate = APIRouter
        Candidate = object
        plain = Candidate()
        router = APIRouter()
        @router.get("/notes")
        async def notes():
            return plain
        """,
    ),
)
def test_http_composition_ignores_non_http_get_and_shadowed_bindings(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "http" / "notes.py", source)

    assert (
        find_http_composition_violations(
            tmp_path,
            policy=_canonical_http_policy(),
        )
        == ()
    )


def test_http_composition_fails_closed_when_lineage_exceeds_budget(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    for index in range(40):
        _write(
            tmp_path / "chain" / f"m{index:04d}.py",
            f"from app.chain.m{index + 1:04d} import Symbol\n",
        )
    _write(
        tmp_path / "chain" / "m0040.py",
        "from fastapi.routing import APIRoute as Symbol\n",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(violation.rule == "http-scan-resource-limit" for violation in violations)


def test_http_composition_inventories_but_rejects_router_alias_decorators(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        """\
        from fastapi import APIRouter

        router = APIRouter(prefix="/notes")
        alias = router

        @alias.get("")
        async def list_notes():
            return []
        """,
    )
    policy = _canonical_http_policy()

    definitions = find_http_endpoint_definitions(tmp_path, policy=policy)
    violations = find_http_composition_violations(tmp_path, policy=policy)

    assert len(definitions) == 1
    assert definitions[0].router == "alias"
    assert any(
        violation.path == "transport/http/notes.py"
        and violation.rule == "http-endpoint-location"
        for violation in violations
    )


def test_http_composition_resolves_destructured_fastapi_router_aliases(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "notes.py",
        """\
        from fastapi import APIRouter

        RouterFactory, ignored = APIRouter, None
        router = RouterFactory(prefix="/notes")

        @router.get("")
        async def list_notes():
            return []
        """,
    )
    policy = _canonical_http_policy()

    assert find_http_composition_violations(tmp_path, policy=policy) == ()
    assert find_http_endpoint_definitions(tmp_path, policy=policy)[0].router == "router"


def test_http_composition_converges_through_deep_route_subclass_lineage(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    classes = [
        "class Route0(APIRoute):\n    pass",
        *(f"class Route{index}(Route{index - 1}):\n    pass" for index in range(1, 24)),
    ]
    _write(
        tmp_path / "transport" / "telegram" / "probe.py",
        "from fastapi.routing import APIRoute\n\n"
        + "\n\n".join(classes)
        + "\n\nhidden = Route23('/', lambda request: request)\n",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.path == "transport/telegram/probe.py"
        and violation.rule == "http-route-construction"
        for violation in violations
    )


def test_http_composition_inventory_and_reachability_are_recursive(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "http" / "farm" / "__init__.py", "")
    _write(
        tmp_path / "transport" / "http" / "farm" / "accounts.py",
        """\
        from fastapi import APIRouter

        router = APIRouter()

        @router.post("/accounts")
        async def create_account():
            return {"ok": True}
        """,
    )
    _write(
        tmp_path / "transport" / "http" / "farm" / "router.py",
        """\
        from fastapi import APIRouter
        from . import accounts

        router = APIRouter(prefix="/farm")
        router.include_router(accounts.router)
        """,
    )
    _write(
        tmp_path / "transport" / "http" / "router.py",
        """\
        from fastapi import APIRouter
        from . import notes
        from .farm.router import router as farm_router

        router = APIRouter(prefix="/api")
        router.include_router(notes.router)
        router.include_router(farm_router)
        """,
    )
    policy = _canonical_http_policy(
        http_modules=(
            "__init__.py",
            "farm/__init__.py",
            "farm/accounts.py",
            "farm/router.py",
            "notes.py",
            "router.py",
        ),
        endpoint_modules=("farm/accounts.py", "notes.py"),
    )

    assert find_http_composition_violations(tmp_path, policy=policy) == ()
    assert tuple(
        definition.path
        for definition in find_http_endpoint_definitions(tmp_path, policy=policy)
    ) == (
        "transport/http/farm/accounts.py",
        "transport/http/notes.py",
    )


def test_nested_router_uses_the_same_static_composition_grammar(tmp_path) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "http" / "farm" / "__init__.py", "")
    _write(
        tmp_path / "transport" / "http" / "farm" / "accounts.py",
        """\
        from fastapi import APIRouter
        router = APIRouter()
        @router.get('/accounts')
        async def accounts():
            return []
        """,
    )
    _write(
        tmp_path / "transport" / "http" / "farm" / "router.py",
        """\
        from fastapi import APIRouter
        from . import accounts
        router = APIRouter()
        helper = lambda: None
        router.include_router(accounts.router)
        """,
    )
    _write(
        tmp_path / "transport" / "http" / "router.py",
        """\
        from fastapi import APIRouter
        from . import notes
        from .farm.router import router as farm_router
        router = APIRouter()
        router.include_router(notes.router)
        router.include_router(farm_router)
        """,
    )
    policy = _canonical_http_policy(
        http_modules=(
            "__init__.py",
            "farm/__init__.py",
            "farm/accounts.py",
            "farm/router.py",
            "notes.py",
            "router.py",
        ),
        endpoint_modules=("farm/accounts.py", "notes.py"),
    )

    violations = find_http_composition_violations(tmp_path, policy=policy)

    assert any(
        violation.path == "transport/http/farm/router.py"
        and violation.rule == "http-aggregator-shape"
        for violation in violations
    )


@pytest.mark.parametrize(
    "replacement",
    (
        "include = app.include_router\ninclude(api_router)",
        "def wire():\n    app.include_router(api_router)\nwire()",
        'getattr(app, "include_router")(api_router)',
        "app.__dict__['include_router'](api_router)",
        "app.__getattribute__('include_router')(api_router)",
        "vars(app)['include_router'](api_router)",
        "object.__getattribute__(app, 'include_' + 'router')(api_router)",
        "app.include_router(api_router)\napp.include_router(api_router)",
        "app.include_router(api_router)\napp.add_api_route('/hidden', lambda: {})",
        "app.include_router(api_router)\napp.routes.append('hidden')",
    ),
)
def test_http_composition_rejects_main_registration_bypasses(
    tmp_path,
    replacement,
) -> None:
    _write_canonical_http_app(tmp_path)
    main = tmp_path / "main.py"
    main.write_text(
        main.read_text(encoding="utf-8").replace(
            "app.include_router(api_router)",
            replacement,
        ),
        encoding="utf-8",
    )

    assert find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )


@pytest.mark.parametrize(
    "extra_source",
    (
        "from app.transport.http.notes import router as notes_router\n",
        "from app.transport import http\n",
        "__import__('app.transport.http.notes')\n",
        "import importlib\nimportlib.import_module('app.transport.http.notes')\n",
        "import operator\noperator.methodcaller(\n"
        "    ''.join(('include', '_router')), api_router\n"
        ")(app)\n",
    ),
)
def test_http_composition_rejects_noncanonical_main_feature_imports(
    tmp_path,
    extra_source,
) -> None:
    _write_canonical_http_app(tmp_path)
    main = tmp_path / "main.py"
    main.write_text(
        main.read_text(encoding="utf-8") + extra_source,
        encoding="utf-8",
    )

    assert find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )


@pytest.mark.parametrize(
    "router_source",
    (
        """\
        from fastapi import APIRouter
        from . import notes
        router = APIRouter()
        router.add_api_route('/hidden', lambda: {})
        """,
        """\
        from fastapi import APIRouter
        from . import notes
        router = APIRouter()
        include = router.include_router
        include(notes.router)
        """,
        """\
        from fastapi import APIRouter
        from . import notes
        router = APIRouter()
        handler = lambda: {}
        router.include_router(notes.router)
        """,
        """\
        from fastapi import APIRouter
        from . import notes
        router = APIRouter()
        @router.get('/hidden')
        async def hidden():
            return {}
        router.include_router(notes.router)
        """,
        """\
        from fastapi import APIRouter
        from . import notes
        router = APIRouter()
        router.include_router(notes.router)
        router.include_router(notes.router)
        """,
        """\
        import importlib
        from fastapi import APIRouter
        notes = importlib.import_module('app.transport.http.notes')
        router = APIRouter()
        router.include_router(notes.router)
        """,
    ),
)
def test_http_composition_rejects_aggregator_executable_bypasses(
    tmp_path,
    router_source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "transport" / "http" / "router.py", router_source)

    assert find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )


def test_http_composition_rejects_orphan_and_programmatic_feature_routes(
    tmp_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(
        tmp_path / "transport" / "http" / "hidden.py",
        """\
        from fastapi import APIRouter
        router = APIRouter()
        @router.get('/hidden')
        async def hidden():
            return {}
        router.add_api_route('/also-hidden', lambda: {})
        """,
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert {violation.rule for violation in violations}.issuperset(
        {
            "http-endpoint-inventory",
            "http-endpoint-reachability",
            "http-module-inventory",
            "http-route-alias",
        }
    )


@pytest.mark.parametrize(
    "relative_path",
    (
        "routes/nested.py",
        "nested/routes.py",
        "nested/auth_routes.py",
        "nested/router.py",
        "deps.py",
        "transport/auth_dependencies.py",
    ),
)
def test_http_composition_rejects_legacy_route_and_dependency_facades(
    tmp_path,
    relative_path,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / relative_path, "# forbidden facade")

    assert find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )


@pytest.mark.parametrize(
    "source",
    (
        "from fastapi import APIRouter\nlegacy_router = APIRouter()\n",
        "from fastapi import FastAPI\nshadow = FastAPI()\n",
        "from app.transport.http import notes\n",
        "from app import main\n",
        "import sys\nsys.modules['app.routes'] = object()\n",
        "def __getattr__(name):\n    return name\n",
        "globals()['__getattr__'] = lambda name: name\n",
    ),
)
def test_http_composition_rejects_dormant_and_dynamic_facades(
    tmp_path,
    source,
) -> None:
    _write_canonical_http_app(tmp_path)
    _write(tmp_path / "application" / "probe.py", source)

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.rule
        in {
            "composition-root-import",
            "dynamic-module-facade",
            "http-app-location",
            "http-facade-import",
            "http-router-location",
        }
        for violation in violations
    )


@pytest.mark.parametrize(
    "extra_source",
    (
        "\nfrom fastapi import APIRouter\nrouter = APIRouter()\n",
        "\nfrom package import create_workspaces_router\n"
        "workspaces_router = create_workspaces_router()\n",
        "\n@router.get('/hidden')\nasync def hidden():\n    return {}\n",
        "\nimport fastapi\n"
        "candidate = fastapi.__dict__['API' + 'Router']()\n"
        "globals()['workspaces_' + 'router'] = candidate\n",
    ),
)
def test_http_composition_keeps_dependencies_transport_only(
    tmp_path,
    extra_source,
) -> None:
    _write_canonical_http_app(tmp_path)
    dependencies = tmp_path / "transport" / "dependencies.py"
    dependencies.write_text(
        dependencies.read_text(encoding="utf-8") + extra_source,
        encoding="utf-8",
    )

    violations = find_http_composition_violations(
        tmp_path,
        policy=_canonical_http_policy(),
    )

    assert any(
        violation.rule
        in {
            "dependency-http-ownership",
            "http-endpoint-location",
            "http-route-reflection",
        }
        for violation in violations
    )


def test_transaction_direct_calls_are_configurable_and_receiver_scoped(
    tmp_path,
) -> None:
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


def test_transaction_inventory_is_lexical_and_keeps_actual_callers(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        session.commit()
        def outer(value=session.begin()):
            @session.rollback()
            def nested():
                session.commit(); session.commit()
            class Worker(session.begin()):
                def generator():
                    yield None
                    session.rollback()
                async def async_generator():
                    yield None
                    await session.commit()
        """,
    )

    assert find_transaction_boundaries(path) == (
        TransactionBoundary("probe.py", 1, 0, "<module>", "session", "commit"),
        TransactionBoundary("probe.py", 2, 16, "<module>", "session", "begin"),
        TransactionBoundary("probe.py", 3, 5, "outer", "session", "rollback"),
        TransactionBoundary("probe.py", 5, 8, "outer.nested", "session", "commit"),
        TransactionBoundary("probe.py", 5, 26, "outer.nested", "session", "commit"),
        TransactionBoundary("probe.py", 6, 17, "outer", "session", "begin"),
        TransactionBoundary(
            "probe.py",
            9,
            12,
            "outer.Worker.generator",
            "session",
            "rollback",
        ),
        TransactionBoundary(
            "probe.py",
            12,
            18,
            "outer.Worker.async_generator",
            "session",
            "commit",
        ),
    )


def test_transaction_inventory_ignores_reachability_and_suspension(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        def sync_generator(session):
            yield None
            yield None
            session.commit()

        async def async_generator(session):
            yield None
            await session.rollback()

        async def abrupt(session, items):
            return
            session.begin()
            for _ in items:
                break
                session.commit()
        """,
    )

    assert [
        (boundary.line, boundary.caller, boundary.receiver, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [
        (4, "sync_generator", "session", "commit"),
        (8, "async_generator", "session", "rollback"),
        (12, "abrupt", "session", "begin"),
        (15, "abrupt", "session", "commit"),
    ]


@pytest.mark.parametrize(
    "source",
    (
        pytest.param(
            "async def f(session):\n    finish = session.commit\n    await finish()\n",
            id="assigned-alias",
        ),
        pytest.param(
            "async def f(session):\n    await (finish := session.commit)()\n",
            id="walrus-alias",
        ),
        pytest.param(
            "async def f(session):\n"
            "    methods = (session.commit,)\n"
            "    (finish,) = methods\n"
            "    await finish()\n",
            id="unpacking-alias",
        ),
        pytest.param(
            "async def f(session):\n"
            "    methods = [session.commit for _ in (1,)]\n"
            "    await methods[0]()\n",
            id="list-comprehension-container",
        ),
        pytest.param(
            "async def f(session):\n"
            "    methods = {'finish': session.commit}\n"
            "    await methods['finish']()\n",
            id="dict-container",
        ),
        pytest.param(
            "async def f(session):\n"
            "    methods = {session.commit}\n"
            "    for finish in methods:\n"
            "        await finish()\n",
            id="set-container",
        ),
        pytest.param(
            "async def f(session, method):\n"
            "    method = 'commit'\n"
            "    await getattr(session, method)()\n",
            id="dynamic-getattr",
        ),
        pytest.param(
            "async def f(session):\n"
            "    args = (session, 'commit')\n"
            "    await getattr(*args)()\n",
            id="starred-getattr",
        ),
        pytest.param(
            "from builtins import getattr as reflect\n"
            "async def f(session):\n"
            "    await reflect(session, 'commit')()\n",
            id="imported-getattr",
        ),
        pytest.param(
            "from builtins import vars as fields, type as kind\n"
            "async def f(session):\n"
            "    await fields(kind(session))['rollback'](session)\n",
            id="imported-namespace-members",
        ),
        pytest.param(
            "import builtins\n"
            "async def f(session):\n"
            "    await builtins.__dict__['getattr'](session, 'commit')()\n",
            id="builtins-mapping",
        ),
        pytest.param(
            "import builtins\n"
            "async def f(session):\n"
            "    lookup = getattr(builtins.__dict__, 'get')\n"
            "    await lookup('getattr')(session, 'commit')()\n",
            id="reflective-mapping-get",
        ),
        pytest.param(
            "async def f(session):\n"
            "    await __import__('builtins').getattr(session, 'commit')()\n",
            id="dynamic-builtins",
        ),
        pytest.param(
            "async def f(session):\n    await type(session).commit(session)\n",
            id="descriptor-owner-call",
        ),
        pytest.param(
            "async def f(session):\n"
            "    await type(session).commit.__get__(session, type(session))()\n",
            id="descriptor-get",
        ),
        pytest.param(
            "async def f(session):\n"
            "    await getattr(session.commit, '__func__')(session)\n",
            id="reflective-descriptor-func",
        ),
        pytest.param(
            "def invoke(finish=session.commit):\n    finish()\ninvoke()\n",
            id="default-alias",
        ),
        pytest.param(
            "@session.commit\ndef decorated():\n    pass\n",
            id="decorator-alias",
        ),
        pytest.param(
            "async def outer(session):\n"
            "    finish = harmless\n"
            "    def set_finish():\n"
            "        nonlocal finish\n"
            "        finish = session.commit\n"
            "    set_finish()\n"
            "    await finish()\n",
            id="nonlocal-setter",
        ),
        pytest.param(
            "finish = harmless\n"
            "class Setter:\n"
            "    def set(self, session):\n"
            "        global finish\n"
            "        finish = session.commit\n"
            "async def f(session):\n"
            "    Setter().set(session)\n"
            "    await finish()\n",
            id="method-global-setter",
        ),
        pytest.param(
            "async def f(session):\n"
            "    finish = harmless\n"
            "    try:\n"
            "        finish = session.commit\n"
            "        1 / 0\n"
            "    except Error:\n"
            "        await finish()\n",
            id="partial-expression-exception",
        ),
        pytest.param(
            "async def f(session):\n"
            "    finish = harmless\n"
            "    try:\n"
            "        raise ExceptionGroup('both', [ValueError(), TypeError()])\n"
            "    except* ValueError:\n"
            "        finish = session.commit\n"
            "    except* TypeError:\n"
            "        await finish()\n",
            id="try-star-setter",
        ),
        pytest.param(
            "async def outer(session, enabled):\n"
            "    finish = harmless\n"
            "    def set_commit():\n"
            "        nonlocal finish\n"
            "        finish = session.commit\n"
            "    def set_harmless():\n"
            "        nonlocal finish\n"
            "        finish = harmless\n"
            "    setter = set_commit if enabled else set_harmless\n"
            "    setter()\n"
            "    await finish()\n",
            id="callable-branch-union",
        ),
        pytest.param(
            "def outer(session):\n"
            "    def pending():\n"
            "        finish = yield session.commit\n"
            "        finish()\n"
            "    iterator = pending()\n"
            "    next(iterator)\n",
            id="yielded-alias",
        ),
        pytest.param(
            "def outer(session):\n"
            "    def pending():\n"
            "        finish = yield harmless\n"
            "        finish()\n"
            "    iterator = pending()\n"
            "    next(iterator)\n"
            "    iterator.send(session.commit)\n",
            id="sent-alias",
        ),
    ),
)
def test_transaction_indirect_corpus_is_rejected_deterministically(
    tmp_path,
    source,
) -> None:
    path = tmp_path / "probe.py"
    _write(path, source)

    assert find_transaction_boundaries(path) == ()
    first = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("probe.py",),
        allowed_function_globs=("probe.py:*",),
    )

    assert first
    assert {violation.rule for violation in first} == {"transaction-indirect"}
    assert all("direct-call grammar" in violation.message for violation in first)
    assert all(
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=("probe.py",),
            allowed_function_globs=("probe.py:*",),
        )
        == first
        for _ in range(10)
    )


def test_nested_and_escaped_generators_are_inventoried_lexically(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        def make(session):
            def inner():
                yield session.commit()
            def wrapper():
                yield from inner()
            return wrapper()

        async def make_async(session):
            async def pending():
                yield session.rollback()
            return pending()
        """,
    )

    assert [
        (boundary.line, boundary.caller, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [
        (3, "make.inner", "commit"),
        (10, "make_async.pending", "rollback"),
    ]


def test_transaction_allowlists_never_exempt_indirect_access(tmp_path) -> None:
    path = tmp_path / "application" / "commands.py"
    _write(
        path,
        """\
        async def create(session):
            await session.commit()
            finish = session.rollback
            await finish()
        """,
    )

    boundaries = find_transaction_boundaries(tmp_path)
    violations = find_transaction_boundary_violations(
        tmp_path,
        allowed_relative_globs=("application/commands.py",),
        allowed_function_globs=("application/commands.py:create",),
    )

    assert boundaries == (
        TransactionBoundary(
            "application/commands.py",
            2,
            10,
            "create",
            "session",
            "commit",
        ),
    )
    assert [(violation.line, violation.rule) for violation in violations] == [
        (3, "transaction-indirect")
    ]


def test_transaction_exact_function_allowlist_applies_only_to_direct_calls(
    tmp_path,
) -> None:
    path = tmp_path / "application" / "notes.py"
    _write(
        path,
        """\
        async def create_note(db):
            await db.commit()

        async def helper(db):
            await db.commit()

        class Worker:
            async def finalize(self, db):
                await db.rollback()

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
        (5, "calls transaction method 'commit' outside an allowed module"),
        (12, "calls transaction method 'rollback' outside an allowed module"),
    ]


def test_legacy_receiver_filter_ignores_proven_unrelated_direct_calls_only(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        async def f(session, source_control):
            await session.commit()
            await source_control.commit()
            finish = session.rollback
            source_finish = source_control.rollback
            await getattr(session, 'begin')()
            await getattr(source_control, 'begin')()
            target = session
            await target.commit()
            args = (session, 'rollback')
            await getattr(*args)()
        """,
    )

    assert find_transaction_boundaries(
        path,
        receiver_names=("session", "db", "uow"),
    ) == (
        TransactionBoundary("probe.py", 2, 10, "f", "session", "commit"),
        TransactionBoundary("probe.py", 9, 10, "f", "target", "commit"),
    )
    violations = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("probe.py",),
        receiver_names=("session", "db", "uow"),
    )

    assert [(violation.line, violation.rule) for violation in violations] == [
        (4, "transaction-indirect"),
        (6, "transaction-indirect"),
        (11, "transaction-indirect"),
    ]


@pytest.mark.parametrize(
    "source",
    (
        "from builtins import getattr as reflect\n"
        "def f(session):\n"
        "    reflect(session, 'harmless')\n",
        "reflect = getattr\ndef f(session):\n    reflect(session, 'harmless')\n",
    ),
)
def test_benign_reflection_aliases_are_not_transactions(tmp_path, source) -> None:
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


def test_transaction_facts_do_not_leak_between_sibling_functions(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "def selected(session):\n"
        "    target = session\n"
        "    method = 'commit'\n"
        "def unrelated(source_control):\n"
        "    target = source_control\n"
        "    target.commit()\n"
        "    method = 'harmless'\n"
        "    getattr(source_control, method)()\n",
    )

    assert (
        find_transaction_boundaries(
            path,
            receiver_names=("session", "db", "uow"),
        )
        == ()
    )
    assert (
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=(),
            receiver_names=("session", "db", "uow"),
        )
        == ()
    )

    method_path = tmp_path / "methods.py"
    _write(
        method_path,
        "def selected():\n"
        "    method = 'commit'\n"
        "def benign(session):\n"
        "    method = 'harmless'\n"
        "    getattr(session, method)()\n",
    )
    assert (
        find_transaction_boundary_violations(
            method_path,
            allowed_relative_globs=(),
        )
        == ()
    )


def test_transaction_facts_inherit_lexically_until_shadowed(tmp_path) -> None:
    inherited = tmp_path / "inherited.py"
    _write(
        inherited,
        "reflect = getattr\n"
        "def outer(session):\n"
        "    method = 'commit'\n"
        "    def inner():\n"
        "        reflect(session, method)()\n",
    )
    assert [
        (violation.line, violation.rule)
        for violation in find_transaction_boundary_violations(
            inherited,
            allowed_relative_globs=("inherited.py",),
        )
    ] == [(5, "transaction-indirect")]

    shadowed = tmp_path / "shadowed.py"
    _write(
        shadowed,
        "reflect = getattr\n"
        "method = 'commit'\n"
        "def benign(session, reflect):\n"
        "    method = 'harmless'\n"
        "    reflect(session, method)()\n",
    )
    assert (
        find_transaction_boundary_violations(
            shadowed,
            allowed_relative_globs=(),
        )
        == ()
    )


def test_receiver_filter_resolves_dotted_receivers_and_local_aliases(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "async def f(self):\n"
        "    await self.session.commit()\n"
        "    await self.source_control.commit()\n"
        "    target = self.session\n"
        "    await target.commit()\n"
        "    source_target = self.source_control\n"
        "    await source_target.commit()\n"
        "    await getattr(self.session, 'rollback')()\n"
        "    await getattr(self.source_control, 'rollback')()\n"
        "    args = (self.session, 'begin')\n"
        "    await getattr(*args)()\n"
        "    await make_session().commit()\n",
    )

    receivers = ("session", "db", "uow")
    assert find_transaction_boundaries(path, receiver_names=receivers) == (
        TransactionBoundary("probe.py", 2, 10, "f", "session", "commit"),
        TransactionBoundary("probe.py", 5, 10, "f", "target", "commit"),
    )
    violations = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("probe.py",),
        receiver_names=receivers,
    )
    assert [(violation.line, violation.rule) for violation in violations] == [
        (8, "transaction-indirect"),
        (11, "transaction-indirect"),
        (12, "transaction-indirect"),
    ]


def test_reflection_folds_strings_and_parameter_defaults_per_scope(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "def concatenated(session):\n"
        "    getattr(session, 'com' + 'mit')()\n"
        "def positional(session, method='commit'):\n"
        "    getattr(session, method)()\n"
        "def keyword(session, *, method='rollback'):\n"
        "    getattr(session, method)()\n"
        "invoke = lambda session, method='begin': getattr(session, method)()\n"
        "def packed(args=(session, 'commit')):\n"
        "    getattr(*args)()\n",
    )

    assert find_transaction_boundaries(path) == ()
    violations = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("probe.py",),
        allowed_function_globs=("probe.py:*",),
    )
    assert [(violation.line, violation.rule) for violation in violations] == [
        (2, "transaction-indirect"),
        (4, "transaction-indirect"),
        (6, "transaction-indirect"),
        (7, "transaction-indirect"),
        (9, "transaction-indirect"),
    ]


def test_transaction_parse_errors_cannot_be_allowlisted(tmp_path) -> None:
    path = tmp_path / "allowed.py"
    path.write_text("async def broken(:\n", encoding="utf-8")

    assert find_transaction_boundaries(path) == ()
    violations = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("allowed.py",),
        allowed_function_globs=("allowed.py:*",),
    )

    assert [
        (violation.path, violation.line, violation.rule) for violation in violations
    ] == [("allowed.py", 1, "source-parse")]


def test_transaction_same_line_inventory_retains_exact_cardinality(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "async def mutate(session):\n"
        "    await session.commit(); await session.commit()\n",
    )

    assert find_transaction_boundaries(path) == (
        TransactionBoundary("probe.py", 2, 10, "mutate", "session", "commit"),
        TransactionBoundary("probe.py", 2, 34, "mutate", "session", "commit"),
    )


def test_transaction_inventory_accepts_only_zero_argument_super_receiver(
    tmp_path,
) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        "class Child(Base):\n"
        "    async def commit(self):\n"
        "        await super().commit()\n",
    )

    assert find_transaction_boundaries(path) == (
        TransactionBoundary("probe.py", 3, 14, "Child.commit", "super", "commit"),
    )
    assert (
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=(),
            allowed_function_globs=("probe.py:Child.commit",),
        )
        == ()
    )


def test_transaction_control_flow_is_lexical_not_path_sensitive(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        async def f(session, items, value):
            if value:
                await session.begin()
            for _ in items:
                break
                await session.commit()
            else:
                await session.rollback()
            try:
                raise Error
            except* Exception:
                await session.commit()
            finally:
                await session.rollback()
            match value:
                case _ if await session.begin():
                    pass
            [session.commit() for _ in items]
            {session.rollback() for _ in items}
            {item: session.begin() for item in items}
        """,
    )

    assert [
        (boundary.line, boundary.method)
        for boundary in find_transaction_boundaries(path)
    ] == [
        (3, "begin"),
        (6, "commit"),
        (8, "rollback"),
        (12, "commit"),
        (14, "rollback"),
        (16, "begin"),
        (18, "commit"),
        (19, "rollback"),
        (20, "begin"),
    ]


def test_transaction_scan_has_no_flow_fixed_point_or_iteration_cap(tmp_path) -> None:
    path = tmp_path / "probe.py"
    aliases = "\n".join(f"    finish{index} = harmless" for index in range(1, 65))
    shifts = "\n".join(
        f"        finish{index} = finish{index - 1}" for index in range(64, 0, -1)
    )
    _write(
        path,
        "async def f(session, enabled):\n"
        "    finish0 = session.commit\n"
        f"{aliases}\n"
        "    while enabled:\n"
        f"{shifts}\n"
        "    await finish64()\n",
    )

    assert find_transaction_boundaries(path) == ()
    first = find_transaction_boundary_violations(
        path,
        allowed_relative_globs=("probe.py",),
    )
    assert [(violation.line, violation.rule) for violation in first] == [
        (2, "transaction-indirect")
    ]
    assert all(
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=("probe.py",),
        )
        == first
        for _ in range(20)
    )


def test_unrelated_and_shadowed_reflection_is_not_a_transaction(tmp_path) -> None:
    path = tmp_path / "probe.py"
    _write(
        path,
        """\
        async def f(session, source_control, getattr):
            await source_control.commit()
            getattr(session, 'harmless')
            getattr(session, 'commit')
        """,
    )

    assert (
        find_transaction_boundaries(
            path,
            receiver_names=("session", "db", "uow"),
        )
        == ()
    )
    assert (
        find_transaction_boundary_violations(
            path,
            allowed_relative_globs=(),
            receiver_names=("session", "db", "uow"),
        )
        == ()
    )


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
