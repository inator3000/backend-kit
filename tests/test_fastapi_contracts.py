from __future__ import annotations

import ast
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
from typing import Annotated

import pytest
from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    FastAPI,
    Header,
    Path as ApiPath,
    Query,
    Security,
)
from fastapi.params import ParamTypes
from fastapi.routing import APIRoute
from fastapi.security import HTTPBearer, OAuth2PasswordBearer, SecurityScopes
from starlette.responses import JSONResponse, PlainTextResponse

from inator_backend_kit.fastapi_contracts import (
    DEFAULT_RUNTIME_STATE_EXCLUSIONS,
    FASTAPI_CONTRACT_FORMAT,
    FastAPIContractPolicy,
    callable_semantic_fingerprint,
    fastapi_contract_inventory,
    fastapi_contract_snapshot,
)


def test_fastapi_contract_scanner_internal_modules_are_bounded_and_exact() -> None:
    package = Path(__import__("inator_backend_kit").__file__).parent
    expected = {
        "fastapi_contracts.py": (
            400,
            (
                "FastAPIContractPolicy",
                "FastAPIContractSnapshot",
                "_PrefixedRouteContext",
                "_route_sequence",
                "_joined_route_path",
                "_effective_api_route_contexts",
                "_path_matches",
                "_application_contract",
                "callable_semantic_fingerprint",
                "fastapi_contract_inventory",
                "_route_dependency_count",
                "fastapi_contract_snapshot",
            ),
            ("_fastapi_contract_serializer", "_fastapi_contract_support"),
        ),
        "_fastapi_contract_serializer.py": (
            700,
            ("_ContractSerializer",),
            ("_fastapi_contract_support",),
        ),
        "_fastapi_contract_support.py": (
            110,
            (
                "_symbol_name",
                "_canonical_digest",
                "_stable_text",
                "_instance_state_items",
                "_unwrap_partial",
                "_callable_kinds",
            ),
            (),
        ),
    }

    for relative_path, (line_budget, definitions, imports) in expected.items():
        source = (package / relative_path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        assert len(source.splitlines()) <= line_budget
        assert (
            tuple(
                node.name
                for node in tree.body
                if isinstance(
                    node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                )
            )
            == definitions
        )
        assert (
            tuple(
                node.module
                for node in tree.body
                if isinstance(node, ast.ImportFrom)
                and node.level == 1
                and node.module is not None
                and node.module.startswith("_fastapi_contract")
            )
            == imports
        )


def _api_route(app: FastAPI, path: str) -> APIRoute:
    return next(
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.path == path
    )


async def _nested_leaf() -> str:
    return "leaf"


async def _replacement_nested_leaf() -> str:
    return "replacement"


async def _nested_parent(
    value: Annotated[str, Depends(_nested_leaf, use_cache=False)],
) -> str:
    return value


async def _nested_endpoint(
    value: Annotated[str, Depends(_nested_parent, scope="request")],
) -> dict[str, str]:
    return {"value": value}


def _parameter_app() -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.post("/items/{item_id}")
    async def endpoint(
        item_id: Annotated[int, ApiPath(gt=0, description="Positive ID")],
        payload: Annotated[
            dict[str, str],
            Body(embed=True, media_type="application/json"),
        ],
        direct_header: str = Header(
            "direct",
            alias="X-Direct-Header",
            convert_underscores=False,
        ),
        annotated_header: Annotated[
            str,
            Header(alias="X-Annotated-Header", convert_underscores=True),
        ] = "annotated",
        query_value: Annotated[
            int,
            Query(ge=1, le=10, description="Bounded query"),
        ] = 2,
        cookie_value: Annotated[str, Cookie(alias="inator_session")] = "cookie",
    ) -> dict[str, bool]:
        return {"ok": bool(item_id and payload)}

    return app


def test_snapshot_freezes_nested_dependency_graph_and_recomputes_derived_state() -> (
    None
):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.get("/nested")(_nested_endpoint)
    route = _api_route(app, "/nested")

    baseline = fastapi_contract_snapshot(app)
    assert baseline.format == FASTAPI_CONTRACT_FORMAT
    assert baseline.route_count == 1
    assert baseline.dependency_count == 3

    nested = route.dependant.dependencies[0].dependencies[0]
    nested.call = _replacement_nested_leaf
    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256

    nested.call = _nested_leaf
    restored = fastapi_contract_snapshot(app)
    assert restored.sha256 == baseline.sha256

    # The scanner recomputes effective scope from this declared value instead
    # of serializing FastAPI's version-specific derived properties.
    route.dependant.scope = "request"
    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256


def test_effective_routes_preserve_mount_prefixes_and_duplicate_inclusion() -> None:
    mounted = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @mounted.get("/inner")
    async def inner() -> dict[str, bool]:
        return {"ok": True}

    root = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    root.mount("/mounted", mounted)
    mounted_snapshot = fastapi_contract_snapshot(root)
    assert mounted_snapshot.route_count == 1
    assert mounted_snapshot.inventory[-1][0][2] == "/mounted/inner"

    feature = APIRouter()

    @feature.get("/duplicate")
    async def duplicate() -> dict[str, bool]:
        return {"ok": True}

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.include_router(feature)
    baseline = fastapi_contract_snapshot(app)
    app.include_router(feature)
    duplicate_snapshot = fastapi_contract_snapshot(app)
    assert baseline.route_count == 1
    assert duplicate_snapshot.route_count == 2
    assert duplicate_snapshot.sha256 != baseline.sha256


@pytest.mark.parametrize(
    ("category", "index", "attribute", "replacement"),
    (
        ("path_params", 0, "in_", ParamTypes.query),
        ("path_params", 0, "description", "Changed path contract"),
        ("query_params", 0, "description", "Changed query contract"),
        ("query_params", 0, "openapi_examples", {"changed": {"value": 3}}),
        ("header_params", 0, "alias", "X-Changed-Direct"),
        ("header_params", 0, "convert_underscores", True),
        ("header_params", 1, "alias", "X-Changed-Annotated"),
        ("cookie_params", 0, "alias", "changed_session"),
        ("body_params", 0, "embed", False),
        ("body_params", 0, "media_type", "application/problem+json"),
    ),
)
def test_compiled_parameter_inventory_rejects_field_only_drift(
    category: str,
    index: int,
    attribute: str,
    replacement: object,
) -> None:
    app = _parameter_app()
    route = _api_route(app, "/items/{item_id}")
    baseline = fastapi_contract_snapshot(app)
    field = getattr(route.dependant, category)[index]

    setattr(field.field_info, attribute, replacement)

    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256


def test_parameter_inventory_covers_all_compiled_locations_in_order() -> None:
    inventory = fastapi_contract_inventory(_parameter_app())
    dependency_inventory = inventory[-1][0][-1]
    root_parameters = dependency_inventory[0][-1]
    assert tuple((category, len(fields)) for category, fields in root_parameters) == (
        ("path_params", 1),
        ("query_params", 1),
        ("header_params", 2),
        ("cookie_params", 1),
        ("body_params", 1),
    )


_DEFAULT_FACTORY_CALLS: Counter[str] = Counter()


def _default_factory(marker: str):
    def generated_default() -> str:
        _DEFAULT_FACTORY_CALLS[marker] += 1
        return marker

    return generated_default


_default_factory_a = _default_factory("factory-a")
_default_factory_b = _default_factory("factory-b")


def test_default_factories_are_fingerprinted_without_execution() -> None:
    _DEFAULT_FACTORY_CALLS.clear()
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/factory")
    async def endpoint(
        request_marker: str = Header(default_factory=_default_factory_a),
    ) -> dict[str, bool]:
        return {"ok": bool(request_marker)}

    field = _api_route(app, "/factory").dependant.header_params[0]
    baseline = fastapi_contract_snapshot(app)
    assert not _DEFAULT_FACTORY_CALLS

    field.field_info.default_factory = _default_factory_b
    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256
    assert not _DEFAULT_FACTORY_CALLS


def test_sensitive_parameter_name_or_alias_redacts_defaults_and_examples() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/secret")
    async def endpoint(
        harmless_name: str = Header(
            "do-not-snapshot-a",
            alias="X-API-Key",
            examples=["also-do-not-snapshot"],
        ),
    ) -> dict[str, bool]:
        return {"ok": bool(harmless_name)}

    field = _api_route(app, "/secret").dependant.header_params[0]
    baseline = fastapi_contract_snapshot(app)
    rendered = repr(baseline.inventory)
    assert "do-not-snapshot" not in rendered

    field.field_info.default = "do-not-snapshot-b"
    field.field_info.examples = ["another-do-not-snapshot"]
    updated = fastapi_contract_snapshot(app)
    assert updated.sha256 == baseline.sha256
    assert "do-not-snapshot" not in repr(updated.inventory)


def _closure_dependency(marker: str):
    async def generated_dependency() -> str:
        return marker

    return generated_dependency


def _secret_dependency(client_secret: str):
    async def generated_dependency() -> bool:
        return bool(client_secret)

    return generated_dependency


class _ConfiguredCallable:
    __slots__ = ("_mode", "client_secret", "header")

    def __init__(self, *, header: str, client_secret: str, mode: str) -> None:
        self.header = header
        self.client_secret = client_secret
        self._mode = mode

    async def __call__(self) -> str:
        return self.header


def test_callable_fingerprints_freeze_config_and_redact_secrets() -> None:
    policy = FastAPIContractPolicy(
        fixed_object_module_prefixes=(
            *FastAPIContractPolicy().fixed_object_module_prefixes,
            __name__,
        )
    )
    closure_a = _closure_dependency("workspace-a")
    closure_b = _closure_dependency("workspace-b")
    secret_a = _secret_dependency("do-not-snapshot-a")
    secret_b = _secret_dependency("do-not-snapshot-b")

    assert closure_a.__qualname__ == closure_b.__qualname__
    assert callable_semantic_fingerprint(closure_a) != callable_semantic_fingerprint(
        closure_b
    )
    assert callable_semantic_fingerprint(secret_a) == callable_semantic_fingerprint(
        secret_b
    )

    primary = _ConfiguredCallable(
        header="X-Primary-Workspace",
        client_secret="do-not-snapshot-a",
        mode="strict",
    )
    same_config = _ConfiguredCallable(
        header="X-Primary-Workspace",
        client_secret="do-not-snapshot-b",
        mode="strict",
    )
    changed_public = _ConfiguredCallable(
        header="X-Secondary-Workspace",
        client_secret="do-not-snapshot-c",
        mode="strict",
    )
    changed_private = _ConfiguredCallable(
        header="X-Primary-Workspace",
        client_secret="do-not-snapshot-d",
        mode="relaxed",
    )
    fingerprint = callable_semantic_fingerprint(primary, policy=policy)
    assert fingerprint == callable_semantic_fingerprint(same_config, policy=policy)
    assert fingerprint != callable_semantic_fingerprint(changed_public, policy=policy)
    assert fingerprint != callable_semantic_fingerprint(
        changed_private,
        policy=policy,
    )
    assert "do-not-snapshot" not in (fingerprint or "")


def _security_app() -> tuple[FastAPI, OAuth2PasswordBearer]:
    oauth = OAuth2PasswordBearer(
        tokenUrl="/token",
        scopes={"read": "Read access", "write": "Write access"},
    )

    async def authorization_boundary(
        security_scopes: SecurityScopes,
        _token: str = Depends(oauth),
    ) -> None:
        return None

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/scoped")
    async def endpoint(
        _authorization: None = Security(
            authorization_boundary,
            scopes=["read"],
        ),
    ) -> dict[str, bool]:
        return {"ok": True}

    return app, oauth


@pytest.mark.parametrize(
    "mutation",
    (
        "own_oauth_scopes",
        "parent_oauth_scopes",
        "security_scopes_param_name",
        "scheme_token_url",
        "scheme_scopes",
    ),
)
def test_security_scopes_and_scheme_configuration_are_frozen(mutation: str) -> None:
    app, oauth = _security_app()
    route = _api_route(app, "/scoped")
    boundary = route.dependant.dependencies[0]
    oauth_dependency = boundary.dependencies[0]
    password_flow = oauth.model.flows.password
    assert password_flow is not None
    baseline = fastapi_contract_snapshot(app)

    if mutation == "own_oauth_scopes":
        boundary.own_oauth_scopes = ["write"]
    elif mutation == "parent_oauth_scopes":
        oauth_dependency.parent_oauth_scopes = ["write"]
    elif mutation == "security_scopes_param_name":
        boundary.security_scopes_param_name = "shadow_scopes"
    elif mutation == "scheme_token_url":
        password_flow.tokenUrl = "/shadow-token"
    else:
        password_flow.scopes["admin"] = "Admin access"

    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256


def test_same_security_class_with_different_public_config_has_distinct_fingerprint() -> (
    None
):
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
    assert callable_semantic_fingerprint(primary) != callable_semantic_fingerprint(
        secondary
    )


@pytest.mark.parametrize(
    ("attribute", "replacement"),
    (
        ("status_code", 203),
        ("summary", "Changed summary"),
        ("description", "Changed description"),
        ("response_model_include", {"visible"}),
        ("response_model_exclude", {"private"}),
        ("response_model_by_alias", False),
        ("response_model_exclude_none", True),
        ("openapi_extra", {"x-contract": "changed"}),
        ("response_class", JSONResponse),
        ("is_json_stream", True),
        ("_embed_body_fields", True),
    ),
)
def test_response_and_openapi_settings_are_frozen(
    attribute: str,
    replacement: object,
) -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get(
        "/response",
        response_class=PlainTextResponse,
        response_model=str,
        status_code=202,
    )
    async def endpoint() -> str:
        return "ok"

    route = _api_route(app, "/response")
    baseline = fastapi_contract_snapshot(app)
    setattr(route, attribute, replacement)
    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256


async def _shared_override_dependency() -> str:
    return "primary"


async def _replacement_override_dependency() -> str:
    return "replacement"


def test_callbacks_and_dependency_overrides_participate_in_contract() -> None:
    callback_router = APIRouter()

    @callback_router.post("/callback")
    async def callback(
        value: Annotated[str, Depends(_shared_override_dependency)],
    ) -> None:
        del value

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.post("/events", callbacks=callback_router.routes)
    async def endpoint(
        value: Annotated[str, Depends(_shared_override_dependency)],
    ) -> None:
        del value

    baseline = fastapi_contract_snapshot(app)
    assert baseline.route_count == 1
    assert baseline.dependency_count == 4

    app.dependency_overrides[_shared_override_dependency] = (
        _replacement_override_dependency
    )
    assert fastapi_contract_snapshot(app).sha256 != baseline.sha256


class _RuntimeDependency:
    def __init__(self, fixed_mode: str) -> None:
        self.fixed_mode = fixed_mode
        self._calls = 0

    async def __call__(self) -> str:
        self._calls += 1
        return self.fixed_mode


@pytest.mark.asyncio
async def test_exact_runtime_state_exclusion_keeps_fixed_config_frozen() -> None:
    dependency = _RuntimeDependency("strict")
    type_name = f"{_RuntimeDependency.__module__}.{_RuntimeDependency.__qualname__}"
    policy = FastAPIContractPolicy(
        runtime_state_exclusions=(
            *DEFAULT_RUNTIME_STATE_EXCLUSIONS,
            (type_name, frozenset({"_calls"})),
        )
    )
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/runtime")
    async def endpoint(value: str = Depends(dependency)) -> str:
        return value

    baseline = fastapi_contract_snapshot(app, policy=policy)
    await dependency()
    assert dependency._calls == 1
    assert fastapi_contract_snapshot(app, policy=policy).sha256 == baseline.sha256

    dependency.fixed_mode = "relaxed"
    assert fastapi_contract_snapshot(app, policy=policy).sha256 != baseline.sha256


def test_path_policy_selects_only_reviewed_effective_routes() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.get("/api/visible")(_nested_endpoint)
    app.get("/api/internal")(_nested_endpoint)
    app.get("/outside")(_nested_endpoint)
    policy = FastAPIContractPolicy(
        include_path_prefixes=("/api",),
        exclude_paths=frozenset({"/api/internal"}),
    )
    snapshot = fastapi_contract_snapshot(app, policy=policy)
    assert snapshot.route_count == 1
    assert snapshot.inventory[-1][0][2] == "/api/visible"

    with pytest.raises(ValueError, match="absolute paths"):
        FastAPIContractPolicy(include_path_prefixes=("api",))
    with pytest.raises(ValueError, match="empty prefix"):
        FastAPIContractPolicy(fixed_object_module_prefixes=("",))
    with pytest.raises(ValueError, match="duplicate type"):
        FastAPIContractPolicy(
            runtime_state_exclusions=(
                ("sample.Type", frozenset({"a"})),
                ("sample.Type", frozenset({"b"})),
            )
        )


def test_inventory_is_json_serializable_and_digest_is_stable_across_processes() -> None:
    app = _parameter_app()
    inventory = fastapi_contract_inventory(app)
    json.dumps(inventory, allow_nan=False)
    assert (
        fastapi_contract_snapshot(app).sha256 == fastapi_contract_snapshot(app).sha256
    )

    source = """
from typing import Annotated
from fastapi import Depends, FastAPI, Header
from inator_backend_kit.fastapi_contracts import fastapi_contract_snapshot

def dependency_factory(header: str):
    async def dependency(value: str = Header(alias=header)) -> str:
        return value
    return dependency

get_workspace = dependency_factory("X-Workspace-ID")
app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

@app.get("/api/items")
async def endpoint(value: Annotated[str, Depends(get_workspace)]) -> dict[str, str]:
    return {"value": value}

print(fastapi_contract_snapshot(app).sha256)
"""
    package_root = Path(__file__).parents[1]
    results = [
        subprocess.run(
            [sys.executable, "-I", "-c", source],
            cwd=package_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        for _ in range(2)
    ]
    assert results[0]
    assert results[0] == results[1]
