from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from functools import partial
from hashlib import sha256
import inspect
import json
from pathlib import Path
import shutil
import subprocess
import sys
from textwrap import dedent
from types import SimpleNamespace
from typing import Annotated, get_args, get_origin

import httpx
import pytest
from fastapi import APIRouter, Body, Depends, FastAPI, Header, Query, Request, Security
from fastapi import Path as PathParameter
from fastapi.security import HTTPBearer, OAuth2PasswordBearer, SecurityScopes
from fastapi.security.base import SecurityBase

from examples.canonical_app.app.main import app
from examples.canonical_app.app.transport.dependencies import NOTE_STORE
from examples.canonical_app.app.transport.http.notes import router as notes_router
from examples.canonical_app.app.transport.http.router import router as api_router
from inator_backend_kit.architecture_testing import (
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
from inator_backend_kit.rate_limit import SlidingWindowRateLimiter


PROJECT_ROOT = Path(__file__).parents[1]
EXAMPLE_APP = PROJECT_ROOT / "examples/canonical_app/app"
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
CANONICAL_HTTP_POLICY = HttpCompositionPolicy(
    package="examples.canonical_app.app",
    expected_http_modules=("__init__.py", "notes.py", "router.py"),
    expected_endpoint_modules=("notes.py",),
)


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
        (3, "436ac414bebb09010cc50fa06ac99ab475a1808804ef1a4cf63bcd8bb39a587d"),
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
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        return f"{module}.{qualname}"
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


_SENSITIVE_CONFIG_NAMES = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "client_secret",
        "cookie",
        "credential",
        "credentials",
        "database_url",
        "dsn",
        "password",
        "passwd",
        "private_key",
        "refresh_token",
        "secret",
        "signing_key",
        "token",
    }
)
_RUNTIME_ONLY_OBJECT_STATE = frozenset(
    {
        "_buckets",
        "_cache",
        "_caches",
        "_checks",
        "_counter",
        "_counters",
        "_lock",
        "_locks",
        "_semaphore",
        "_semaphores",
    }
)


def _is_sensitive_config_name(name: str | None) -> bool:
    if name is None:
        return False
    normalized = name.lower().replace("-", "_")
    return normalized in _SENSITIVE_CONFIG_NAMES or normalized.endswith(
        ("_password", "_secret", "_token", "_key", "_credential")
    )


def _semantic_config(
    value: object,
    *,
    field_name: str | None = None,
    seen: frozenset[int] = frozenset(),
) -> object:
    if _is_sensitive_config_name(field_name):
        identity = _symbol_name(value) if callable(value) else _symbol_name(type(value))
        return ("redacted", identity)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return ("redacted-bytes",)
    if isinstance(value, Enum):
        return ("enum", _symbol_name(type(value)), _semantic_config(value.value))
    if isinstance(value, type):
        return ("type", _symbol_name(value))
    if callable(value):
        return ("callable", _callable_fingerprint(value, seen=seen))

    identity = id(value)
    if identity in seen:
        return ("cycle", _symbol_name(value))
    nested_seen = seen | {identity}

    if isinstance(value, Mapping):
        normalized_items = (
            (
                _semantic_config(key, seen=nested_seen),
                _semantic_config(
                    item,
                    field_name=key if isinstance(key, str) else None,
                    seen=nested_seen,
                ),
            )
            for key, item in value.items()
        )
        return (
            "mapping",
            tuple(sorted(normalized_items, key=repr)),
        )
    if isinstance(value, (list, tuple)):
        return (
            type(value).__name__,
            tuple(_semantic_config(item, seen=nested_seen) for item in value),
        )
    if isinstance(value, (set, frozenset)):
        items = tuple(_semantic_config(item, seen=nested_seen) for item in value)
        return (type(value).__name__, tuple(sorted(items, key=repr)))
    if is_dataclass(value) and not isinstance(value, type):
        return (
            "dataclass",
            _symbol_name(type(value)),
            tuple(
                (
                    field.name,
                    _semantic_config(
                        getattr(value, field.name),
                        field_name=field.name,
                        seen=nested_seen,
                    ),
                )
                for field in fields(value)
            ),
        )
    attributes = getattr(value, "__dict__", None)
    if isinstance(attributes, Mapping):
        return (
            "object",
            _symbol_name(type(value)),
            _object_state_semantic_config(value, seen=nested_seen),
        )
    return ("opaque", _symbol_name(value))


def _object_state_semantic_config(
    value: object,
    *,
    seen: frozenset[int],
) -> tuple[tuple[str, object], ...]:
    attributes = getattr(value, "__dict__", None)
    if not isinstance(attributes, Mapping):
        return ()
    return tuple(
        (
            name,
            (
                "runtime-state",
                _symbol_name(type(item)),
            )
            if name in _RUNTIME_ONLY_OBJECT_STATE
            else _semantic_config(item, field_name=name, seen=seen),
        )
        for name, item in sorted(attributes.items())
        if isinstance(name, str) and not name.startswith("__")
    )


def _function_semantic_config(
    function: object,
    *,
    seen: frozenset[int],
) -> tuple[object, ...]:
    defaults = getattr(function, "__defaults__", None) or ()
    code = function.__code__
    positional_names = code.co_varnames[: code.co_argcount]
    default_names = positional_names[-len(defaults) :] if defaults else ()
    positional_defaults = tuple(
        (
            name,
            _semantic_config(default, field_name=name, seen=seen),
        )
        for name, default in zip(default_names, defaults, strict=True)
    )
    keyword_defaults = tuple(
        (
            name,
            _semantic_config(default, field_name=name, seen=seen),
        )
        for name, default in sorted(
            (getattr(function, "__kwdefaults__", None) or {}).items()
        )
    )
    closure = tuple(
        (
            name,
            _semantic_config(cell.cell_contents, field_name=name, seen=seen),
        )
        for name, cell in zip(
            code.co_freevars,
            getattr(function, "__closure__", None) or (),
            strict=True,
        )
    )
    return positional_defaults, keyword_defaults, closure


def _callable_instance_semantic_config(
    value: object,
    *,
    seen: frozenset[int],
) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return tuple(
            (
                field.name,
                _semantic_config(
                    getattr(value, field.name),
                    field_name=field.name,
                    seen=seen,
                ),
            )
            for field in fields(value)
        )
    state = _object_state_semantic_config(value, seen=seen)
    return state if state else ("opaque",)


def _callable_fingerprint(
    value: object | None,
    *,
    seen: frozenset[int] = frozenset(),
) -> str | None:
    if value is None:
        return None
    identity = _symbol_name(value)
    value_id = id(value)
    if value_id in seen:
        payload: object = ("cycle", identity)
    elif isinstance(value, SecurityBase):
        payload = (
            "security",
            identity,
            value.scheme_name,
            value.auto_error,
            json.dumps(
                value.model.model_dump(
                    mode="json",
                    by_alias=True,
                    exclude_none=False,
                ),
                sort_keys=True,
                separators=(",", ":"),
            ),
        )
    elif isinstance(value, partial):
        nested_seen = seen | {value_id}
        payload = (
            "partial",
            _callable_fingerprint(value.func, seen=nested_seen),
            _semantic_config(value.args, seen=nested_seen),
            _semantic_config(value.keywords or {}, seen=nested_seen),
        )
    elif inspect.ismethod(value):
        nested_seen = seen | {value_id}
        payload = (
            "bound-method",
            _function_semantic_config(value.__func__, seen=nested_seen),
            _semantic_config(value.__self__, field_name="bound_self", seen=nested_seen),
        )
    elif inspect.isfunction(value):
        payload = (
            "function",
            _function_semantic_config(value, seen=seen | {value_id}),
        )
    else:
        payload = (
            "callable-object",
            identity,
            _callable_instance_semantic_config(value, seen=seen | {value_id}),
        )
    digest = sha256(repr(payload).encode()).hexdigest()
    return f"{identity}#{digest}"


def _resolved_response_class(context: object) -> object:
    response_class = context.response_class
    return getattr(response_class, "value", response_class)


def _unwrapped_dependency_call(value: object | None) -> object | None:
    while isinstance(value, partial):
        value = value.func
    return None if value is None else inspect.unwrap(value)


def _dependency_callable_matches(
    value: object | None,
    predicate: Callable[[object], bool],
) -> bool:
    if value is None:
        return False
    while isinstance(value, partial):
        value = value.func
    unwrapped = inspect.unwrap(value)
    if predicate(value) or predicate(unwrapped):
        return True
    if inspect.isclass(unwrapped):
        return False
    for candidate in (value, unwrapped):
        dunder_call = getattr(candidate, "__call__", None)
        if dunder_call is None:
            continue
        while isinstance(dunder_call, partial):
            dunder_call = dunder_call.func
        if predicate(dunder_call) or predicate(inspect.unwrap(dunder_call)):
            return True
    return False


def _dependency_callable_kind(value: object | None) -> str:
    if _dependency_callable_matches(value, inspect.isasyncgenfunction):
        return "async-generator"
    if _dependency_callable_matches(value, inspect.isgeneratorfunction):
        return "generator"
    return "function"


def _dependency_scope_contract(dependant: object) -> tuple[object, ...]:
    # FastAPI has exposed these derived values as both cached attributes and
    # module functions; recompute them from the declared dependency graph.
    own_scopes = tuple(getattr(dependant, "own_oauth_scopes", None) or ())
    parent_scopes = tuple(getattr(dependant, "parent_oauth_scopes", None) or ())
    effective_scopes = list(parent_scopes)
    for scope in own_scopes:
        if scope not in effective_scopes:
            effective_scopes.append(scope)

    callable_kind = _dependency_callable_kind(dependant.call)
    configured_scope = dependant.scope
    effective_scope = configured_scope
    if effective_scope is None and callable_kind in {"async-generator", "generator"}:
        effective_scope = "request"

    unwrapped_call = _unwrapped_dependency_call(dependant.call)
    is_security_scheme = isinstance(unwrapped_call, SecurityBase)
    uses_scopes = bool(own_scopes) or dependant.security_scopes_param_name is not None
    uses_scopes = (
        uses_scopes
        or is_security_scheme
        or any(
            _dependency_scope_contract(child)[-1] for child in dependant.dependencies
        )
    )
    return (
        tuple(effective_scopes),
        own_scopes,
        parent_scopes,
        effective_scope,
        callable_kind == "async-generator",
        callable_kind == "generator",
        is_security_scheme,
        uses_scopes,
    )


async def _async_generator_dependency():
    yield "value"


def _generator_dependency():
    yield "value"


async def _ordinary_dependency() -> str:
    return "value"


def _scope_dependant(
    call: object,
    *,
    scope: str | None = None,
    own: tuple[str, ...] = (),
    parent: tuple[str, ...] = (),
    children: tuple[object, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        call=call,
        scope=scope,
        own_oauth_scopes=list(own) or None,
        parent_oauth_scopes=list(parent) or None,
        dependencies=list(children),
        security_scopes_param_name=None,
    )


def _annotation_contract(annotation: object) -> object:
    origin = get_origin(annotation)
    if origin is not None:
        return (
            "generic",
            _annotation_contract(origin),
            tuple(_annotation_contract(argument) for argument in get_args(annotation)),
        )
    if isinstance(annotation, type):
        return ("type", _symbol_name(annotation))
    if annotation is None or isinstance(annotation, (bool, int, float, str)):
        return annotation
    return ("annotation", _symbol_name(annotation), repr(annotation))


_FIELD_INFO_PARAMETER_VALUE_STATE = frozenset(
    {
        "default",
        "default_factory",
        "example",
        "examples",
        "json_schema_extra",
        "openapi_examples",
    }
)


def _field_info_state_field_name(
    *,
    parameter_name: str,
    state_name: str,
) -> str:
    if state_name in _FIELD_INFO_PARAMETER_VALUE_STATE:
        return parameter_name
    return state_name


def _parameter_semantic_name(field: object) -> str:
    alias = field.alias
    if isinstance(alias, str) and _is_sensitive_config_name(alias):
        return alias
    return field.name


def _field_info_contract(field: object) -> tuple[object, ...]:
    field_info = field.field_info
    semantic_name = _parameter_semantic_name(field)
    data = field_info.asdict()
    attributes = data["attributes"]
    return (
        _symbol_name(field_info),
        _annotation_contract(data["annotation"]),
        _semantic_config(data["metadata"]),
        tuple(
            (
                name,
                _semantic_config(
                    value,
                    field_name=_field_info_state_field_name(
                        parameter_name=semantic_name,
                        state_name=name,
                    ),
                ),
            )
            for name, value in sorted(attributes.items())
        ),
        (
            "instance-state",
            tuple(
                (
                    name,
                    _semantic_config(
                        value,
                        field_name=_field_info_state_field_name(
                            parameter_name=semantic_name,
                            state_name=name,
                        ),
                    ),
                )
                for name, value in sorted(vars(field_info).items())
            ),
        ),
    )


def _compiled_parameter_field_contract(field: object) -> tuple[object, ...]:
    field_info = field.field_info
    semantic_name = _parameter_semantic_name(field)
    if field_info.default_factory is not None:
        default_contract: object = (
            "factory",
            _semantic_config(field_info.default_factory, field_name=semantic_name),
        )
    else:
        default_contract = _semantic_config(
            field_info.default,
            field_name=semantic_name,
        )
    return (
        _symbol_name(field),
        field.name,
        field.alias,
        field_info.is_required(),
        field.mode,
        _annotation_contract(field_info.annotation),
        default_contract,
        _field_info_contract(field),
    )


def _compiled_parameter_inventory(dependant: object) -> tuple[tuple[object, ...], ...]:
    return tuple(
        (
            category,
            tuple(
                _compiled_parameter_field_contract(field)
                for field in getattr(dependant, category)
            ),
        )
        for category in (
            "path_params",
            "query_params",
            "header_params",
            "cookie_params",
            "body_params",
        )
    )


def _dependency_inventory(
    dependant: object,
    *,
    parent_path: tuple[tuple[int, str | None], ...] = (),
) -> tuple[tuple[object, ...], ...]:
    scope_contract = _dependency_scope_contract(dependant)
    inventory: list[tuple[object, ...]] = [
        (
            parent_path,
            _callable_fingerprint(dependant.call),
            dependant.name,
            dependant.use_cache,
            dependant.scope,
            dependant.path,
            dependant.request_param_name,
            dependant.websocket_param_name,
            dependant.http_connection_param_name,
            dependant.response_param_name,
            dependant.background_tasks_param_name,
            dependant.security_scopes_param_name,
            *scope_contract,
            _compiled_parameter_inventory(dependant),
        )
    ]
    for index, dependency in enumerate(dependant.dependencies):
        path = (*parent_path, (index, dependency.name))
        inventory.extend(_dependency_inventory(dependency, parent_path=path))
    return tuple(inventory)


def _dependency_inventory_snapshot(dependant: object) -> tuple[int, str]:
    inventory = _dependency_inventory(dependant)
    return len(inventory), sha256(repr(inventory).encode()).hexdigest()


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
            _dependency_inventory_snapshot(context.dependant),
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


_oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/token",
    scopes={"notes:read": "Read notes", "notes:write": "Write notes"},
)


async def _scoped_actor(
    token: Annotated[str, Security(_oauth2_scheme, scopes=["notes:read"])],
) -> str:
    return token


async def _scoped_workspace(
    actor: Annotated[str, Depends(_scoped_actor)],
) -> str:
    return actor


async def _scoped_endpoint(
    security_scopes: SecurityScopes,
    workspace: Annotated[str, Depends(_scoped_workspace)],
) -> dict[str, str]:
    return {"workspace": workspace, "scopes": " ".join(security_scopes.scopes)}


def _closure_dependency_factory(marker: str):
    async def generated_dependency() -> str:
        return marker

    return generated_dependency


def _default_dependency_factory(default: str):
    async def generated_dependency(value: str = default) -> str:
        return value

    return generated_dependency


def _keyword_default_dependency_factory(default: str):
    async def generated_dependency(*, value: str = default) -> str:
        return value

    return generated_dependency


def _secret_dependency_factory(client_secret: str):
    async def generated_dependency() -> bool:
        return bool(client_secret)

    return generated_dependency


class _ConfiguredCallableDependency:
    def __init__(self, *, header: str, client_secret: str) -> None:
        self.header = header
        self.client_secret = client_secret

    async def __call__(self) -> str:
        return self.header


class _WorkspaceHeaderConfig:
    def __init__(self, *, header: str, client_secret: str) -> None:
        self.header = header
        self.client_secret = client_secret


def _configured_closure_dependency_factory(config: _WorkspaceHeaderConfig):
    async def generated_dependency() -> str:
        return config.header

    return generated_dependency


async def _direct_header_dependency(
    value: str = Header(alias="X-Special", convert_underscores=True),
) -> str:
    return value


async def _annotated_header_dependency(
    value: Annotated[
        str,
        Header(alias="X-Annotated", convert_underscores=True),
    ],
) -> str:
    return value


async def _compiled_parameter_endpoint(
    payload: Annotated[
        dict[str, str],
        Body(embed=True, media_type="application/json"),
    ],
    direct_header: Annotated[str, Depends(_direct_header_dependency)],
    annotated_header: Annotated[str, Depends(_annotated_header_dependency)],
    limit: Annotated[int, Query(alias="limit", ge=1, deprecated=False)] = 10,
) -> dict[str, object]:
    return {
        "payload": payload,
        "direct_header": direct_header,
        "annotated_header": annotated_header,
        "limit": limit,
    }


async def _path_parameter_endpoint(
    item_id: Annotated[str, PathParameter(min_length=1)],
) -> dict[str, str]:
    return {"item_id": item_id}


async def _secret_header_dependency(
    access_token: str = Header(default="do-not-snapshot-a"),
) -> str:
    return access_token


async def _secret_header_endpoint(
    access_token: Annotated[str, Depends(_secret_header_dependency)],
) -> dict[str, str]:
    return {"access_token": access_token}


async def _sensitive_alias_header_dependency(
    value: str = Header(
        default="do-not-snapshot-alias-a",
        alias="Authorization",
        openapi_examples={
            "credential": {"value": "do-not-snapshot-alias-a"},
        },
    ),
) -> str:
    return value


async def _sensitive_alias_header_endpoint(
    value: Annotated[str, Depends(_sensitive_alias_header_dependency)],
) -> dict[str, str]:
    return {"value": value}


def _raising_default_factory(marker: str):
    def generated_default() -> str:
        raise AssertionError(f"default factory executed: {marker}")

    return generated_default


_default_factory_a = _raising_default_factory("factory-a")
_default_factory_b = _raising_default_factory("factory-b")


async def _default_factory_header_dependency(
    request_marker: str = Header(default_factory=_default_factory_a),
) -> str:
    return request_marker


async def _default_factory_header_endpoint(
    request_marker: Annotated[str, Depends(_default_factory_header_dependency)],
) -> dict[str, str]:
    return {"request_marker": request_marker}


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


def test_effective_route_digest_is_stable_across_fresh_processes() -> None:
    script = dedent(
        """
        import runpy

        module = runpy.run_path("tests/test_canonical_application_example.py")
        inventory = module["_effective_route_inventory"](module["app"])
        print(inventory[0][-1])
        """
    )

    outputs = tuple(
        subprocess.check_output(
            [sys.executable, "-c", script],
            cwd=PROJECT_ROOT,
            text=True,
        ).strip()
        for _ in range(2)
    )

    assert (
        outputs
        == ("(3, '436ac414bebb09010cc50fa06ac99ab475a1808804ef1a4cf63bcd8bb39a587d')",)
        * 2
    )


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
    route = next(route for route in candidate.routes if route.path == "/nested")
    dependency_inventory = _dependency_inventory(route.dependant)

    assert frozen[0][-1][0] == 3
    assert tuple(entry[:5] for entry in dependency_inventory) == (
        (
            (),
            _callable_fingerprint(_nested_dependency_endpoint),
            None,
            True,
            "function",
        ),
        (
            ((0, "value"),),
            _callable_fingerprint(_nested_dependency_parent),
            "value",
            True,
            "request",
        ),
        (
            ((0, "value"), (0, "value")),
            _callable_fingerprint(_nested_dependency_leaf),
            "value",
            False,
            "function",
        ),
    )

    route.dependant.dependencies[0].dependencies[
        0
    ].call = _replacement_nested_dependency_leaf

    assert _effective_route_inventory(candidate) != frozen


def test_dependency_inventory_rejects_nested_security_scope_only_drift() -> None:
    candidate = FastAPI()
    candidate.get("/scoped")(_scoped_endpoint)
    route = next(route for route in candidate.routes if route.path == "/scoped")
    frozen = _dependency_inventory(route.dependant)

    assert frozen[0][11] == "security_scopes"
    oauth_dependency = route.dependant.dependencies[0].dependencies[0].dependencies[0]
    assert oauth_dependency.own_oauth_scopes == ["notes:read"]
    assert next(entry for entry in frozen if entry[13] == ("notes:read",))[14] == ()

    oauth_dependency.own_oauth_scopes[:] = ["notes:write"]

    assert _dependency_inventory(route.dependant) != frozen


def test_dependency_inventory_rejects_declared_oauth_scope_order_drift() -> None:
    dependant = SimpleNamespace(
        path_params=[],
        query_params=[],
        header_params=[],
        cookie_params=[],
        body_params=[],
        dependencies=[],
        name=None,
        call=_nested_dependency_leaf,
        request_param_name=None,
        websocket_param_name=None,
        http_connection_param_name=None,
        response_param_name=None,
        background_tasks_param_name=None,
        security_scopes_param_name=None,
        own_oauth_scopes=["notes:read", "notes:write"],
        parent_oauth_scopes=None,
        use_cache=True,
        path="/scoped",
        scope=None,
    )
    frozen = _dependency_inventory(dependant)

    assert frozen[0][12] == ("notes:read", "notes:write")
    assert frozen[0][13] == ("notes:read", "notes:write")
    dependant.own_oauth_scopes.reverse()

    assert _dependency_inventory(dependant) != frozen


def test_dependency_scope_contract_reconstructs_callable_kinds_and_scope() -> None:
    assert _dependency_scope_contract(_scope_dependant(_generator_dependency)) == (
        (),
        (),
        (),
        "request",
        False,
        True,
        False,
        False,
    )
    assert _dependency_scope_contract(
        _scope_dependant(_async_generator_dependency)
    ) == ((), (), (), "request", True, False, False, False)
    assert _dependency_scope_contract(
        _scope_dependant(_async_generator_dependency, scope="function")
    ) == ((), (), (), "function", True, False, False, False)


def test_dependency_scope_contract_reconstructs_security_scheme() -> None:
    scheme = HTTPBearer(auto_error=False)

    assert _dependency_scope_contract(_scope_dependant(scheme)) == (
        (),
        (),
        (),
        None,
        False,
        False,
        True,
        True,
    )


def test_dependency_scope_contract_reconstructs_nested_scope_semantics() -> None:
    leaf = _scope_dependant(
        _ordinary_dependency,
        own=("leaf:read", "shared"),
        parent=("route:read", "shared"),
    )
    root = _scope_dependant(_ordinary_dependency, children=(leaf,))

    assert _dependency_scope_contract(leaf) == (
        ("route:read", "shared", "leaf:read"),
        ("leaf:read", "shared"),
        ("route:read", "shared"),
        None,
        False,
        False,
        False,
        True,
    )
    assert _dependency_scope_contract(root)[-1] is True


def test_dependency_inventory_ignores_framework_private_cache_shape() -> None:
    semantic_state = {
        "path_params": [],
        "query_params": [],
        "header_params": [],
        "cookie_params": [],
        "body_params": [],
        "dependencies": [],
        "name": None,
        "call": _nested_dependency_leaf,
        "request_param_name": None,
        "websocket_param_name": None,
        "http_connection_param_name": None,
        "response_param_name": None,
        "background_tasks_param_name": None,
        "security_scopes_param_name": None,
        "own_oauth_scopes": None,
        "parent_oauth_scopes": None,
        "use_cache": True,
        "path": "/stable",
        "scope": None,
    }
    dependency_without_private_cache = SimpleNamespace(**semantic_state)
    dependency_with_stale_private_cache = SimpleNamespace(
        **semantic_state,
        oauth_scopes=["stale:scope"],
        computed_scope="request",
        is_async_gen_callable=True,
        is_gen_callable=True,
        _is_security_scheme=True,
        security_scopes=["stale:scope"],
        _uses_scopes=True,
    )

    assert _dependency_inventory(
        dependency_without_private_cache
    ) == _dependency_inventory(dependency_with_stale_private_cache)


def test_dependency_inventory_rejects_security_scheme_config_only_drift() -> None:
    candidate = FastAPI()
    candidate.get("/scoped")(_scoped_endpoint)
    route = next(route for route in candidate.routes if route.path == "/scoped")
    frozen = _dependency_inventory(route.dependant)
    password_flow = _oauth2_scheme.model.flows.password
    assert password_flow is not None
    original_token_url = password_flow.tokenUrl

    try:
        password_flow.tokenUrl = "/different-token-endpoint"
        assert _dependency_inventory(route.dependant) != frozen
    finally:
        password_flow.tokenUrl = original_token_url


def test_callable_fingerprint_freezes_defaults_kwdefaults_and_closure_config() -> None:
    closure_a = _closure_dependency_factory("workspace-a")
    closure_b = _closure_dependency_factory("workspace-b")
    default_a = _default_dependency_factory("header-a")
    default_b = _default_dependency_factory("header-b")
    keyword_a = _keyword_default_dependency_factory("mode-a")
    keyword_b = _keyword_default_dependency_factory("mode-b")

    assert _symbol_name(closure_a) == _symbol_name(closure_b)
    assert _callable_fingerprint(closure_a) != _callable_fingerprint(closure_b)
    assert _callable_fingerprint(default_a) != _callable_fingerprint(default_b)
    assert _callable_fingerprint(keyword_a) != _callable_fingerprint(keyword_b)


def test_callable_fingerprint_redacts_secret_closure_values() -> None:
    secret_a = _secret_dependency_factory("do-not-snapshot-a")
    secret_b = _secret_dependency_factory("do-not-snapshot-b")

    fingerprint_a = _callable_fingerprint(secret_a)
    fingerprint_b = _callable_fingerprint(secret_b)

    assert fingerprint_a == fingerprint_b
    assert fingerprint_a is not None
    assert "do-not-snapshot" not in fingerprint_a


def test_callable_fingerprint_distinguishes_same_class_security_config() -> None:
    primary = HTTPBearer(
        scheme_name="primary",
        bearerFormat="JWT",
        auto_error=True,
    )
    secondary = HTTPBearer(
        scheme_name="secondary",
        bearerFormat="opaque",
        auto_error=False,
    )

    assert type(primary) is type(secondary)
    assert _symbol_name(primary) == _symbol_name(secondary)
    assert _callable_fingerprint(primary) != _callable_fingerprint(secondary)


def test_callable_fingerprint_freezes_public_instance_config_and_redacts_secrets() -> (
    None
):
    primary = _ConfiguredCallableDependency(
        header="X-Primary-Workspace",
        client_secret="do-not-snapshot-a",
    )
    secondary = _ConfiguredCallableDependency(
        header="X-Secondary-Workspace",
        client_secret="do-not-snapshot-b",
    )
    same_public_config = _ConfiguredCallableDependency(
        header="X-Primary-Workspace",
        client_secret="do-not-snapshot-c",
    )

    primary_fingerprint = _callable_fingerprint(primary)
    assert primary_fingerprint != _callable_fingerprint(secondary)
    assert primary_fingerprint == _callable_fingerprint(same_public_config)
    assert primary_fingerprint is not None
    assert "do-not-snapshot" not in primary_fingerprint


def test_callable_fingerprint_freezes_mutable_captured_object_config() -> None:
    config = _WorkspaceHeaderConfig(
        header="X-Workspace",
        client_secret="do-not-snapshot-a",
    )
    dependency = _configured_closure_dependency_factory(config)
    frozen = _callable_fingerprint(dependency)

    config.header = "X-Changed-Workspace"
    changed = _callable_fingerprint(dependency)
    config.client_secret = "do-not-snapshot-b"

    assert changed != frozen
    assert _callable_fingerprint(dependency) == changed
    assert changed is not None
    assert "do-not-snapshot" not in changed


def test_callable_fingerprint_freezes_limiter_config_but_not_runtime_state() -> None:
    limiter = SlidingWindowRateLimiter(
        limit=2,
        window_seconds=60,
        max_keys=8,
        detail="Bounded test limiter",
    )
    frozen = _callable_fingerprint(limiter)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/limited",
            "raw_path": b"/limited",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 50000),
            "server": ("test", 80),
            "scheme": "http",
            "http_version": "1.1",
        }
    )

    limiter(request)

    assert _callable_fingerprint(limiter) == frozen
    limiter._limit = 3
    assert _callable_fingerprint(limiter) != frozen


@pytest.mark.parametrize(
    ("field_key", "attribute", "replacement"),
    (
        ("direct_header", "convert_underscores", False),
        ("annotated_header", "alias", "X-Changed-Annotation"),
        ("annotated_header", "convert_underscores", False),
        ("query", "deprecated", True),
        ("query", "openapi_examples", {"changed": {"value": 2}}),
        ("body", "media_type", "application/problem+json"),
        ("body", "embed", False),
        ("body", "example", {"changed": "contract"}),
    ),
)
def test_compiled_parameter_inventory_rejects_field_info_only_drift(
    field_key: str,
    attribute: str,
    replacement: object,
) -> None:
    candidate = FastAPI()
    candidate.post("/compiled")(_compiled_parameter_endpoint)
    route = next(route for route in candidate.routes if route.path == "/compiled")
    frozen = _dependency_inventory(route.dependant)
    fields = {
        "direct_header": route.dependant.dependencies[0].header_params[0],
        "annotated_header": route.dependant.dependencies[1].header_params[0],
        "query": route.dependant.query_params[0],
        "body": route.dependant.body_params[0],
    }

    setattr(fields[field_key].field_info, attribute, replacement)

    assert _dependency_inventory(route.dependant) != frozen


def test_compiled_parameter_inventory_rejects_field_info_metadata_only_drift() -> None:
    candidate = FastAPI()
    candidate.post("/compiled")(_compiled_parameter_endpoint)
    route = next(route for route in candidate.routes if route.path == "/compiled")
    query_field = route.dependant.query_params[0]
    frozen = _dependency_inventory(route.dependant)
    ge_constraint = query_field.field_info.metadata[0]

    query_field.field_info.metadata = [type(ge_constraint)(ge=2)]

    assert _dependency_inventory(route.dependant) != frozen


def test_compiled_parameter_inventory_rejects_path_location_only_drift() -> None:
    candidate = FastAPI()
    candidate.get("/items/{item_id}")(_path_parameter_endpoint)
    route = next(
        route for route in candidate.routes if route.path == "/items/{item_id}"
    )
    path_field = route.dependant.path_params[0]
    frozen = _dependency_inventory(route.dependant)

    path_field.field_info.in_ = Query().in_

    assert _dependency_inventory(route.dependant) != frozen


def test_compiled_parameter_inventory_redacts_secret_defaults() -> None:
    candidate = FastAPI()
    candidate.get("/secret")(_secret_header_endpoint)
    route = next(route for route in candidate.routes if route.path == "/secret")
    secret_field = route.dependant.dependencies[0].header_params[0]
    frozen = _dependency_inventory(route.dependant)

    assert "do-not-snapshot-a" not in repr(frozen)
    secret_field.field_info.default = "do-not-snapshot-b"

    updated = _dependency_inventory(route.dependant)
    assert updated == frozen
    assert "do-not-snapshot-b" not in repr(updated)


def test_compiled_parameter_inventory_redacts_sensitive_alias_values() -> None:
    candidate = FastAPI()
    candidate.get("/sensitive-alias")(_sensitive_alias_header_endpoint)
    route = next(
        route for route in candidate.routes if route.path == "/sensitive-alias"
    )
    secret_field = route.dependant.dependencies[0].header_params[0]
    frozen = _dependency_inventory(route.dependant)

    assert "do-not-snapshot-alias-a" not in repr(frozen)
    secret_field.field_info.default = "do-not-snapshot-alias-b"
    secret_field.field_info.openapi_examples = {
        "credential": {"value": "do-not-snapshot-alias-b"},
    }

    updated = _dependency_inventory(route.dependant)
    assert updated == frozen
    assert "do-not-snapshot-alias-b" not in repr(updated)


def test_compiled_parameter_inventory_never_executes_default_factories() -> None:
    candidate = FastAPI()
    candidate.get("/factory")(_default_factory_header_endpoint)
    route = next(route for route in candidate.routes if route.path == "/factory")
    factory_field = route.dependant.dependencies[0].header_params[0]
    frozen = _dependency_inventory(route.dependant)

    factory_field.field_info.default_factory = _default_factory_b

    assert _dependency_inventory(route.dependant) != frozen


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
        find_http_composition_violations(
            EXAMPLE_APP,
            policy=CANONICAL_HTTP_POLICY,
        )
    )
    assert find_http_endpoint_definitions(
        EXAMPLE_APP,
        policy=CANONICAL_HTTP_POLICY,
    ) == (
        HttpEndpointDefinition(
            "transport/http/notes.py",
            14,
            0,
            "router",
            "post",
            "create_note",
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
