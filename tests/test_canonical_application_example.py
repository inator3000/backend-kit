from __future__ import annotations

import ast
from pathlib import Path
import shutil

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
EXPECTED_APP_MODULES = (
    "__init__.py",
    "application/__init__.py",
    "application/notes.py",
    "contracts/__init__.py",
    "contracts/notes.py",
    "domain/__init__.py",
    "domain/notes.py",
    "infrastructure/__init__.py",
    "infrastructure/notes.py",
    "main.py",
    "ports/__init__.py",
    "ports/notes.py",
    "transport/__init__.py",
    "transport/dependencies.py",
    "transport/http/__init__.py",
    "transport/http/notes.py",
    "transport/http/router.py",
)
EXPECTED_TRANSPORT_MODULES = (
    "__init__.py",
    "dependencies.py",
    "http/__init__.py",
    "http/notes.py",
    "http/router.py",
)
EXPECTED_HTTP_FEATURES = ("notes",)
ROUTE_WIRING_ATTRIBUTES = frozenset(
    {
        "add_api_route",
        "add_route",
        "__dict__",
        "__getattribute__",
        "append",
        "delete",
        "extend",
        "get",
        "head",
        "include_router",
        "mount",
        "options",
        "patch",
        "post",
        "put",
        "router",
        "routes",
    }
)
REFLECTIVE_ROUTE_CALLS = frozenset({"delattr", "getattr", "hasattr", "setattr", "vars"})


def _include_router_calls(tree: ast.AST) -> tuple[ast.Call, ...]:
    return tuple(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "include_router"
    )


def _static_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _static_string(node.left)
        right = _static_string(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _assert_exact_main_router_wiring(app_root: Path) -> None:
    main_path = app_root / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename="main.py")
    assert_no_architecture_violations(
        find_import_boundary_violations(
            main_path,
            policy=ImportBoundaryPolicy(
                package="examples.canonical_app.app",
                forbidden_prefixes=(),
            ),
        )
    )

    http_imports: list[ast.Import | ast.ImportFrom] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
            "transport.http" in alias.name for alias in node.names
        ):
            http_imports.append(node)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if "transport.http" in module or (
                module.endswith("transport")
                and any(alias.name == "http" for alias in node.names)
            ):
                http_imports.append(node)

    assert len(http_imports) == 1
    imported_router = http_imports[0]
    assert imported_router in tree.body
    assert isinstance(imported_router, ast.ImportFrom)
    assert imported_router.level == 1
    assert imported_router.module == "transport.http.router"
    assert tuple((alias.name, alias.asname) for alias in imported_router.names) == (
        ("router", "api_router"),
    )

    exact_include_statements = tuple(
        statement
        for statement in tree.body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Attribute)
        and isinstance(statement.value.func.value, ast.Name)
        and statement.value.func.value.id == "app"
        and statement.value.func.attr == "include_router"
        and len(statement.value.args) == 1
        and isinstance(statement.value.args[0], ast.Name)
        and statement.value.args[0].id == "api_router"
        and not statement.value.keywords
    )
    assert len(exact_include_statements) == 1
    exact_include = exact_include_statements[0].value
    wiring_attributes = tuple(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr in ROUTE_WIRING_ATTRIBUTES
    )
    assert wiring_attributes == (exact_include.func,)
    assert _include_router_calls(tree) == (exact_include,)
    assert tuple(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "api_router"
    ) == (exact_include.args[0],)
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in REFLECTIVE_ROUTE_CALLS
        for node in ast.walk(tree)
    )
    assert not any(
        _static_string(node) in ROUTE_WIRING_ATTRIBUTES
        for node in ast.walk(tree)
        if isinstance(node, (ast.Constant, ast.BinOp))
    )
    assert not any(
        isinstance(node, ast.Call) and ast.unparse(node.func).endswith("APIRouter")
        for node in ast.walk(tree)
    )


def _assert_exact_router_aggregator(app_root: Path) -> None:
    path = app_root / "transport/http/router.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename="router.py")
    assert len(tree.body) == 3 + len(EXPECTED_HTTP_FEATURES)

    fastapi_import = tree.body[0]
    assert isinstance(fastapi_import, ast.ImportFrom)
    assert fastapi_import.level == 0
    assert fastapi_import.module == "fastapi"
    assert tuple((alias.name, alias.asname) for alias in fastapi_import.names) == (
        ("APIRouter", None),
    )

    feature_import = tree.body[1]
    assert isinstance(feature_import, ast.ImportFrom)
    assert feature_import.level == 1
    assert feature_import.module is None
    assert tuple((alias.name, alias.asname) for alias in feature_import.names) == tuple(
        (feature, None) for feature in EXPECTED_HTTP_FEATURES
    )

    router_assignment = tree.body[2]
    assert isinstance(router_assignment, ast.Assign)
    assert len(router_assignment.targets) == 1
    assert isinstance(router_assignment.targets[0], ast.Name)
    assert router_assignment.targets[0].id == "router"
    assert isinstance(router_assignment.value, ast.Call)
    assert isinstance(router_assignment.value.func, ast.Name)
    assert router_assignment.value.func.id == "APIRouter"
    assert router_assignment.value.args == []
    assert router_assignment.value.keywords == []

    for statement, feature in zip(tree.body[3:], EXPECTED_HTTP_FEATURES, strict=True):
        assert isinstance(statement, ast.Expr)
        assert isinstance(statement.value, ast.Call)
        call = statement.value
        assert isinstance(call.func, ast.Attribute)
        assert isinstance(call.func.value, ast.Name)
        assert call.func.value.id == "router"
        assert call.func.attr == "include_router"
        assert len(call.args) == 1
        included = call.args[0]
        assert isinstance(included, ast.Attribute)
        assert isinstance(included.value, ast.Name)
        assert included.value.id == feature
        assert included.attr == "router"
        assert call.keywords == []


def _assert_exact_http_namespace(app_root: Path) -> None:
    assert (
        tuple(
            path.relative_to(app_root).as_posix()
            for path in sorted(app_root.rglob("*.py"))
        )
        == EXPECTED_APP_MODULES
    )
    assert (app_root / "transport/dependencies.py").is_file()
    assert (
        tuple(
            path.relative_to(app_root / "transport").as_posix()
            for path in sorted((app_root / "transport").rglob("*.py"))
        )
        == EXPECTED_TRANSPORT_MODULES
    )

    legacy_routes = tuple(
        path.relative_to(app_root).as_posix()
        for path in sorted(app_root.rglob("*"))
        if path != app_root / "transport/http/router.py"
        and (
            any(
                part in {"route", "routes"} for part in path.relative_to(app_root).parts
            )
            or path.name in {"route.py", "routes.py"}
            or path.name.endswith(("_route.py", "_routes.py"))
        )
    )
    assert legacy_routes == ()
    _assert_exact_main_router_wiring(app_root)
    _assert_exact_router_aggregator(app_root)


def _copy_example_app(tmp_path: Path) -> Path:
    copied = tmp_path / "app"
    shutil.copytree(EXAMPLE_APP, copied)
    return copied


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
    _assert_exact_http_namespace(EXAMPLE_APP)


@pytest.mark.parametrize(
    "router_source",
    (
        pytest.param(
            "from fastapi import APIRouter\n"
            "from . import notes\n"
            "router = APIRouter()\n"
            "router.include_router(notes.router)\n"
            "router.add_api_route('/hidden', lambda: {})\n",
            id="add-api-route-lambda",
        ),
        pytest.param(
            "from fastapi import APIRouter\n"
            "from . import notes\n"
            "router = APIRouter()\n"
            "include = router.include_router\n"
            "include(notes.router)\n",
            id="aliased-include",
        ),
        pytest.param(
            "from fastapi import APIRouter\n"
            "from . import notes\n"
            "router = APIRouter()\n"
            "handler = lambda: {}\n"
            "router.include_router(notes.router)\n",
            id="module-lambda",
        ),
        pytest.param(
            "from fastapi import APIRouter\n"
            "from . import notes\n"
            "router = APIRouter()\n"
            "@router.get('/hidden')\n"
            "async def hidden():\n"
            "    return {}\n"
            "router.include_router(notes.router)\n",
            id="endpoint-in-aggregator",
        ),
        pytest.param(
            "from fastapi import APIRouter\n"
            "from . import notes\n"
            "router = APIRouter()\n"
            "router.include_router(notes.router)\n"
            "router.include_router(notes.router)\n",
            id="duplicate-include",
        ),
    ),
)
def test_router_aggregator_ratchet_rejects_executable_bypasses(
    tmp_path: Path,
    router_source: str,
) -> None:
    copied = _copy_example_app(tmp_path)
    (copied / "transport/http/router.py").write_text(
        router_source,
        encoding="utf-8",
    )

    with pytest.raises(AssertionError):
        _assert_exact_http_namespace(copied)


@pytest.mark.parametrize(
    "replacement",
    (
        pytest.param(
            "include = app.include_router\ninclude(api_router)",
            id="aliased-include",
        ),
        pytest.param(
            "def wire():\n    app.include_router(api_router)\nwire()",
            id="nested-include",
        ),
        pytest.param(
            'getattr(app, "include_router")(api_router)',
            id="getattr-include",
        ),
        pytest.param(
            "app.__dict__['include_router'](api_router)",
            id="dict-include",
        ),
        pytest.param(
            "app.__getattribute__('include_router')(api_router)",
            id="getattribute-include",
        ),
        pytest.param(
            "vars(app)['include_router'](api_router)",
            id="vars-include",
        ),
        pytest.param(
            "object.__getattribute__(app, 'include_' + 'router')(api_router)",
            id="folded-reflective-include",
        ),
        pytest.param(
            "app.include_router(api_router)\napp.include_router(api_router)",
            id="duplicate-include",
        ),
        pytest.param(
            "app.include_router(api_router)\napp.add_api_route('/hidden', lambda: {})",
            id="other-route-wiring",
        ),
    ),
)
def test_main_router_ratchet_rejects_aliased_nested_and_indirect_wiring(
    tmp_path: Path,
    replacement: str,
) -> None:
    copied = _copy_example_app(tmp_path)
    main_path = copied / "main.py"
    source = main_path.read_text(encoding="utf-8")
    main_path.write_text(
        source.replace("app.include_router(api_router)", replacement),
        encoding="utf-8",
    )

    with pytest.raises(AssertionError):
        _assert_exact_http_namespace(copied)


@pytest.mark.parametrize(
    "extra_source",
    (
        pytest.param(
            "from examples.canonical_app.app.transport.http.notes "
            "import router as notes_router\n",
            id="absolute-feature-import",
        ),
        pytest.param(
            "__import__('examples.canonical_app.app.transport.http.notes')\n",
            id="dynamic-feature-import",
        ),
        pytest.param(
            "import importlib\n"
            "importlib.import_module("
            "'examples.canonical_app.app.transport.http.notes')\n",
            id="importlib-feature-import",
        ),
        pytest.param(
            "from .transport import http\n",
            id="package-feature-import",
        ),
    ),
)
def test_main_router_ratchet_rejects_noncanonical_feature_imports(
    tmp_path: Path,
    extra_source: str,
) -> None:
    copied = _copy_example_app(tmp_path)
    main_path = copied / "main.py"
    main_path.write_text(
        main_path.read_text(encoding="utf-8") + extra_source,
        encoding="utf-8",
    )

    with pytest.raises(AssertionError):
        _assert_exact_http_namespace(copied)


@pytest.mark.parametrize(
    "relative_path",
    (
        "routes/nested.py",
        "nested/routes.py",
        "nested/auth_routes.py",
        "nested/route.py",
        "transport/auth_dependencies.py",
        "transport/http/extra.py",
    ),
)
def test_http_namespace_ratchet_rejects_legacy_and_extra_modules(
    tmp_path: Path,
    relative_path: str,
) -> None:
    copied = _copy_example_app(tmp_path)
    extra = copied / relative_path
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("# forbidden compatibility module\n", encoding="utf-8")

    with pytest.raises(AssertionError):
        _assert_exact_http_namespace(copied)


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
