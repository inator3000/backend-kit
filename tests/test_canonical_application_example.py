from __future__ import annotations

import ast
from pathlib import Path

import httpx
import pytest

from examples.canonical_app.app.main import app
from examples.canonical_app.app.transport.dependencies import NOTE_STORE
from inator_backend_kit.architecture_testing import (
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


EXAMPLE_APP = Path(__file__).parents[1] / "examples/canonical_app/app"


def _include_router_calls(tree: ast.AST) -> tuple[ast.Call, ...]:
    return tuple(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "include_router"
    )


@pytest.mark.asyncio
async def test_canonical_app_command_and_error_contract_end_to_end() -> None:
    NOTE_STORE.clear()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        created = await client.post("/api/notes", json={"title": "Roadmap"})
        conflict = await client.post("/api/notes", json={"title": "Roadmap"})
        invalid = await client.post(
            "/api/notes",
            json={"title": "Another", "unexpected": True},
        )

    assert created.status_code == 200
    assert created.json()["title"] == "Roadmap"
    assert conflict.status_code == 409
    assert conflict.json() == {
        "detail": {
            "code": "note.title_conflict",
            "message": "A note with this title already exists",
            "params": {"title": "Roadmap"},
        }
    }
    assert invalid.status_code == 422


def test_canonical_app_has_one_fail_closed_http_namespace() -> None:
    assert (EXAMPLE_APP / "transport/dependencies.py").is_file()
    assert tuple(
        path.relative_to(EXAMPLE_APP / "transport/http").as_posix()
        for path in sorted((EXAMPLE_APP / "transport/http").rglob("*.py"))
    ) == ("__init__.py", "notes.py", "router.py")

    legacy_routes = tuple(
        path.relative_to(EXAMPLE_APP).as_posix()
        for path in sorted(EXAMPLE_APP.rglob("*.py"))
        if "routes" in path.relative_to(EXAMPLE_APP).parts
        or path.name == "routes.py"
        or path.name.endswith("_routes.py")
    )
    assert legacy_routes == ()

    main_tree = ast.parse(
        (EXAMPLE_APP / "main.py").read_text(encoding="utf-8"),
        filename="main.py",
    )
    main_http_imports = tuple(
        (
            node.level,
            node.module,
            tuple((alias.name, alias.asname) for alias in node.names),
        )
        for node in ast.walk(main_tree)
        if isinstance(node, ast.ImportFrom)
        and node.module is not None
        and node.module.startswith("transport.http")
    )
    assert main_http_imports == (
        (1, "transport.http.router", (("router", "api_router"),)),
    )
    main_includes = _include_router_calls(main_tree)
    assert len(main_includes) == 1
    assert len(main_includes[0].args) == 1
    assert isinstance(main_includes[0].args[0], ast.Name)
    assert main_includes[0].args[0].id == "api_router"

    aggregator_tree = ast.parse(
        (EXAMPLE_APP / "transport/http/router.py").read_text(encoding="utf-8"),
        filename="transport/http/router.py",
    )
    assert not any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        for node in ast.walk(aggregator_tree)
    )
    relative_imports = tuple(
        (
            node.level,
            node.module,
            tuple((alias.name, alias.asname) for alias in node.names),
        )
        for node in ast.walk(aggregator_tree)
        if isinstance(node, ast.ImportFrom) and node.level
    )
    assert relative_imports == ((1, None, (("notes", None),)),)
    aggregator_includes = _include_router_calls(aggregator_tree)
    assert len(aggregator_includes) == 1
    assert ast.unparse(aggregator_includes[0].func.value) == "router"
    assert len(aggregator_includes[0].args) == 1
    assert ast.unparse(aggregator_includes[0].args[0]) == "notes.router"


def test_canonical_app_satisfies_shared_architecture_ratchets() -> None:
    pure_policy = ImportBoundaryPolicy(
        package="examples.canonical_app.app.application",
        forbidden_prefixes=(
            "fastapi",
            "starlette",
            "examples.canonical_app.app.transport",
            "examples.canonical_app.app.infrastructure",
        ),
        allowed_application_prefixes=(
            "examples.canonical_app.app.application",
            "examples.canonical_app.app.contracts",
            "examples.canonical_app.app.domain",
            "examples.canonical_app.app.ports",
        ),
    )
    assert_no_architecture_violations(
        find_import_boundary_violations(
            EXAMPLE_APP / "application",
            policy=pure_policy,
        )
    )
    assert_no_architecture_violations(
        find_route_adapter_violations(
            EXAMPLE_APP / "transport/http",
            policy=RouteAdapterPolicy(
                package="examples.canonical_app.app.transport.http",
                delegate_prefixes=("examples.canonical_app.app.application",),
            ),
        )
    )
    assert find_transaction_boundaries(EXAMPLE_APP) == (
        TransactionBoundary(
            "application/notes.py",
            32,
            14,
            "create_note",
            "uow",
            "commit",
        ),
        TransactionBoundary(
            "infrastructure/notes.py",
            51,
            18,
            "InMemoryNoteUnitOfWork.__aexit__",
            "self",
            "rollback",
        ),
    )
    assert_no_architecture_violations(
        find_transaction_boundary_violations(
            EXAMPLE_APP,
            allowed_relative_globs=("infrastructure/notes.py",),
            allowed_function_globs=("application/notes.py:create_note",),
        )
    )
    assert_no_architecture_violations(
        find_import_cycle_violations(
            EXAMPLE_APP,
            policy=ImportCyclePolicy(
                package="examples.canonical_app.app",
                include_prefixes=(
                    "examples.canonical_app.app.application",
                    "examples.canonical_app.app.domain",
                    "examples.canonical_app.app.ports",
                ),
            ),
        )
    )
