from __future__ import annotations

import ast
from pathlib import Path
import shutil
from textwrap import dedent
from typing import Annotated

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI

from examples.canonical_app.app.main import app
from examples.canonical_app.app.transport.dependencies import NOTE_STORE
from examples.canonical_app.app.transport.http.notes import router as notes_router
from examples.canonical_app.app.transport.http.router import router as api_router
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


def _ast_inventory(source: str) -> str:
    return ast.dump(ast.parse(dedent(source)), include_attributes=False)


EXPECTED_MAIN_AST = _ast_inventory(
    '''
    """Composition root for the canonical example."""

    from fastapi import FastAPI
    from inator_backend_kit.errors import ErrorKind
    from inator_backend_kit.http_errors import (
        application_error_http_spec,
        install_application_error_handler,
    )

    from .transport.http.router import router as api_router


    app = FastAPI(title="Canonical Inator application")
    install_application_error_handler(
        app,
        catalog={
            "note.title_conflict": application_error_http_spec(ErrorKind.CONFLICT),
        },
    )
    app.include_router(api_router)


    __all__ = ["app"]
    '''
)
EXPECTED_DEPENDENCIES_AST = _ast_inventory(
    '''
    """FastAPI dependencies that construct scalar context and app-owned ports."""

    from typing import Annotated
    from uuid import UUID

    from fastapi import Depends
    from inator_backend_kit.context import OperationContext

    from ..infrastructure.notes import InMemoryNoteUnitOfWork
    from ..ports.notes import NoteUnitOfWork


    NOTE_STORE = {}


    async def verified_operation_context() -> OperationContext:
        return OperationContext(
            actor_id=1,
            workspace_id=UUID("0198a706-4990-72e7-8902-a1f274f84be8"),
            role="owner",
            auth_kind="jwt",
        )


    async def note_uow() -> NoteUnitOfWork:
        return InMemoryNoteUnitOfWork(NOTE_STORE)


    OperationContextDependency = Annotated[
        OperationContext,
        Depends(verified_operation_context),
    ]
    NoteUnitOfWorkDependency = Annotated[NoteUnitOfWork, Depends(note_uow)]


    __all__ = [
        "NOTE_STORE",
        "NoteUnitOfWorkDependency",
        "OperationContextDependency",
        "note_uow",
        "verified_operation_context",
    ]
    '''
)
EXPECTED_FEATURE_MODULE_ASTS = {
    "notes.py": _ast_inventory(
        '''
        """One-call HTTP adapter for notes."""

        from fastapi import APIRouter

        from ...application import notes as note_commands
        from ...contracts.notes import CreateNoteIn, NoteOut
        from ..dependencies import (
            NoteUnitOfWorkDependency,
            OperationContextDependency,
        )


        router = APIRouter(prefix="/api/notes", tags=["notes"])


        @router.post("", response_model=NoteOut)
        async def create_note(
            payload: CreateNoteIn,
            context: OperationContextDependency,
            uow: NoteUnitOfWorkDependency,
        ) -> NoteOut:
            return await note_commands.create_note(
                payload,
                context=context,
                uow=uow,
            )


        __all__ = ["router"]
        '''
    ),
}
EXPECTED_EFFECTIVE_ROUTE_INVENTORY = (
    (
        "/api/notes",
        "/api/notes",
        ("POST",),
        "create_note",
        "create_note_api_notes_post",
        None,
        None,
        ("notes",),
        True,
        "Successful Response",
        None,
        True,
        "starlette.responses.JSONResponse",
        "application/json",
        "examples.canonical_app.app.transport.http.notes.create_note",
        "examples.canonical_app.app.contracts.notes.NoteOut",
        (
            (
                ((0, "context"),),
                "examples.canonical_app.app.transport.dependencies."
                "verified_operation_context",
                True,
                None,
            ),
            (
                ((1, "uow"),),
                "examples.canonical_app.app.transport.dependencies.note_uow",
                True,
                None,
            ),
        ),
    ),
)


def _assert_exact_main_router_wiring(app_root: Path) -> None:
    main_path = app_root / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"), filename="main.py")
    assert ast.dump(tree, include_attributes=False) == EXPECTED_MAIN_AST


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


def _assert_exact_feature_route_modules(app_root: Path) -> None:
    http_root = app_root / "transport/http"
    assert tuple(sorted(EXPECTED_FEATURE_MODULE_ASTS)) == tuple(
        f"{feature}.py" for feature in EXPECTED_HTTP_FEATURES
    )
    for relative_path, expected_ast in EXPECTED_FEATURE_MODULE_ASTS.items():
        path = http_root / relative_path
        tree = ast.parse(
            path.read_text(encoding="utf-8"),
            filename=f"transport/http/{relative_path}",
        )
        assert ast.dump(tree, include_attributes=False) == expected_ast


def _assert_exact_dependencies_module(app_root: Path) -> None:
    path = app_root / "transport/dependencies.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename="dependencies.py")
    assert ast.dump(tree, include_attributes=False) == EXPECTED_DEPENDENCIES_AST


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
    _assert_exact_dependencies_module(app_root)
    _assert_exact_main_router_wiring(app_root)
    _assert_exact_router_aggregator(app_root)
    _assert_exact_feature_route_modules(app_root)


def _copy_example_app(tmp_path: Path) -> Path:
    copied = tmp_path / "app"
    shutil.copytree(EXAMPLE_APP, copied)
    return copied


def _symbol_name(value: object | None) -> str | None:
    if value is None:
        return None
    return f"{value.__module__}.{value.__qualname__}"


def _resolved_response_class(context: object) -> object:
    response_class = context.response_class
    return getattr(response_class, "value", response_class)


def _dependency_inventory(
    dependant: object,
    *,
    parent_path: tuple[tuple[int, str | None], ...] = (),
) -> tuple[tuple[object, ...], ...]:
    inventory: list[tuple[object, ...]] = []
    for index, dependency in enumerate(dependant.dependencies):
        path = (*parent_path, (index, dependency.name))
        inventory.append(
            (
                path,
                _symbol_name(dependency.call),
                dependency.use_cache,
                dependency.scope,
            )
        )
        inventory.extend(_dependency_inventory(dependency, parent_path=path))
    return tuple(inventory)


def _effective_route_inventory(application: FastAPI) -> tuple[tuple[object, ...], ...]:
    contexts: list[object] = []
    for route in application.routes:
        effective_contexts = getattr(route, "effective_route_contexts", None)
        if callable(effective_contexts):
            contexts.extend(effective_contexts())
        elif hasattr(route, "dependant"):
            contexts.append(route)
    return tuple(
        (
            context.path,
            context.path_format,
            tuple(sorted(context.methods or ())),
            context.name,
            context.unique_id,
            context.operation_id,
            context.status_code,
            tuple(context.tags or ()),
            context.include_in_schema,
            context.response_description,
            context.deprecated,
            context.strict_content_type,
            _symbol_name(_resolved_response_class(context)),
            getattr(_resolved_response_class(context), "media_type", None),
            _symbol_name(context.endpoint),
            _symbol_name(context.response_model),
            _dependency_inventory(context.dependant),
        )
        for context in contexts
    )


def _assert_effective_route_inventory(application: FastAPI) -> None:
    assert _effective_route_inventory(application) == EXPECTED_EFFECTIVE_ROUTE_INVENTORY


async def _nested_dependency_leaf() -> str:
    return "leaf"


async def _replacement_nested_dependency_leaf() -> str:
    return "replacement"


async def _nested_dependency_parent(
    value: Annotated[
        str,
        Depends(_nested_dependency_leaf, use_cache=False, scope="function"),
    ],
) -> str:
    return value


async def _nested_dependency_endpoint(
    value: Annotated[str, Depends(_nested_dependency_parent, scope="request")],
) -> dict[str, str]:
    return {"value": value}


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


def test_canonical_composed_app_effective_route_inventory_is_exact() -> None:
    _assert_effective_route_inventory(app)


def test_effective_route_inventory_rejects_duplicate_aggregator_inclusion() -> None:
    candidate = FastAPI()
    candidate.include_router(api_router)
    candidate.include_router(api_router)

    with pytest.raises(AssertionError):
        _assert_effective_route_inventory(candidate)


def test_effective_route_inventory_rejects_hidden_feature_route() -> None:
    feature = APIRouter()
    feature.include_router(notes_router)
    feature.add_api_route("/hidden", lambda: {}, methods=["GET"])
    candidate = FastAPI()
    candidate.include_router(feature)

    with pytest.raises(AssertionError):
        _assert_effective_route_inventory(candidate)


def test_effective_route_inventory_freezes_recursive_dependency_graph() -> None:
    candidate = FastAPI()
    candidate.get("/nested")(_nested_dependency_endpoint)
    frozen = _effective_route_inventory(candidate)

    assert frozen[0][-1] == (
        (
            ((0, "value"),),
            _symbol_name(_nested_dependency_parent),
            True,
            "request",
        ),
        (
            ((0, "value"), (0, "value")),
            _symbol_name(_nested_dependency_leaf),
            False,
            "function",
        ),
    )

    route = next(route for route in candidate.routes if route.path == "/nested")
    route.dependant.dependencies[0].dependencies[
        0
    ].call = _replacement_nested_dependency_leaf

    assert _effective_route_inventory(candidate) != frozen


def test_feature_module_ratchet_rejects_module_level_route_mutation(
    tmp_path: Path,
) -> None:
    copied = _copy_example_app(tmp_path)
    feature = copied / "transport/http/notes.py"
    feature.write_text(
        feature.read_text(encoding="utf-8")
        + "\nrouter.add_api_route('/hidden', lambda: {})\n",
        encoding="utf-8",
    )

    with pytest.raises(AssertionError):
        _assert_exact_http_namespace(copied)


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
        pytest.param(
            "import operator\n"
            "operator.methodcaller(\n"
            "    ''.join(('include', '_router')),\n"
            "    globals()[''.join(('api', '_router'))],\n"
            ")(app)\n",
            id="operator-methodcaller-include",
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


@pytest.mark.parametrize(
    "extra_source",
    (
        pytest.param(
            "\nfrom fastapi import APIRouter\nrouter = APIRouter()\n",
            id="api-router",
        ),
        pytest.param(
            "\nfrom package import create_workspaces_router\n"
            "workspaces_router = create_workspaces_router()\n",
            id="shared-router-factory",
        ),
        pytest.param(
            "\n@router.get('/hidden')\nasync def hidden():\n    return {}\n",
            id="endpoint-decorator",
        ),
        pytest.param(
            "\nimport fastapi\n"
            "candidate = fastapi.__dict__['API' + 'Router']()\n"
            "globals()['workspaces_' + 'router'] = candidate\n",
            id="dynamic-api-router-export",
        ),
    ),
)
def test_dependency_module_ratchet_rejects_http_router_ownership(
    tmp_path: Path,
    extra_source: str,
) -> None:
    copied = _copy_example_app(tmp_path)
    dependencies = copied / "transport/dependencies.py"
    dependencies.write_text(
        dependencies.read_text(encoding="utf-8") + extra_source,
        encoding="utf-8",
    )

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
