"""Deterministic, secret-safe runtime contracts for composed FastAPI apps.

The static scanners in :mod:`inator_backend_kit.architecture_testing` prove
where HTTP adapters live and how they are composed. This module complements
them by inventorying what FastAPI actually compiled: effective routes,
response settings, parameter fields and the complete dependency graph.

Inventories intentionally contain only JSON-compatible semantic values. They
can therefore be inspected while reviewing a deliberate contract change, while
:func:`fastapi_contract_snapshot` provides compact route/node counts and a
SHA-256 digest for diagnostics. Consumer tests should assert public behavior or
OpenAPI rather than freeze these implementation-derived values.

Deprecated since 0.25.0, removed in 3.0: no application uses it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
import warnings

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.routing import compile_path

from ._fastapi_contract_serializer import _ContractSerializer
from ._fastapi_contract_support import _canonical_digest

try:  # FastAPI 0.139+ preserves effective mounted/included route contexts.
    from fastapi.routing import iter_route_contexts as _fastapi_route_contexts
except ImportError:  # pragma: no cover - compatibility with older consumers
    _fastapi_route_contexts = None

warnings.warn(
    "inator_backend_kit.fastapi_contracts is deprecated since 0.25.0 and will be "
    "removed in 3.0: no application uses it; test public behaviour or OpenAPI instead",
    DeprecationWarning,
    stacklevel=2,
)


FASTAPI_CONTRACT_FORMAT = "inator.fastapi-contract.v1"

DEFAULT_SENSITIVE_CONFIG_NAMES = frozenset(
    {
        "_secret_value",
        "access_key",
        "access_token",
        "api_key",
        "authorization",
        "bearer",
        "client_secret",
        "cookie",
        "credential",
        "credentials",
        "database_url",
        "dsn",
        "encryption_key",
        "passphrase",
        "password",
        "passwd",
        "private_key",
        "refresh_token",
        "secret",
        "secret_key",
        "session_cookie",
        "signing_key",
        "token",
    }
)
DEFAULT_SENSITIVE_CONFIG_SUFFIXES = (
    "_credential",
    "_key",
    "_password",
    "_secret",
    "_token",
)
DEFAULT_RUNTIME_STATE_EXCLUSIONS = (
    (
        "inator_backend_kit.rate_limit.SlidingWindowRateLimiter",
        frozenset({"_buckets", "_checks", "_lock"}),
    ),
)

SemanticValue = object
RouteInventory = tuple[tuple[SemanticValue, ...], ...]


@dataclass(frozen=True, slots=True)
class FastAPIContractPolicy:
    """Controls route selection, secret detection and reviewed state ignores.

    ``runtime_state_exclusions`` names mutable attributes that should not enter
    the diagnostic inventory. ``fixed_object_module_prefixes`` selects
    application-owned object state; external framework objects remain opaque
    unless explicitly selected. Consumer tests should not pin these diagnostic
    details or their digest.
    """

    include_path_prefixes: tuple[str, ...] = ()
    exclude_paths: frozenset[str] = frozenset()
    sensitive_names: frozenset[str] = DEFAULT_SENSITIVE_CONFIG_NAMES
    sensitive_suffixes: tuple[str, ...] = DEFAULT_SENSITIVE_CONFIG_SUFFIXES
    fixed_object_module_prefixes: tuple[str, ...] = (
        "app.",
        "inator_backend_kit.",
    )
    runtime_state_exclusions: tuple[tuple[str, frozenset[str]], ...] = (
        DEFAULT_RUNTIME_STATE_EXCLUSIONS
    )

    def __post_init__(self) -> None:
        for prefix in self.include_path_prefixes:
            if not prefix.startswith("/"):
                raise ValueError("include_path_prefixes must contain absolute paths")
        for path in self.exclude_paths:
            if not path.startswith("/"):
                raise ValueError("exclude_paths must contain absolute paths")
        if any(not prefix for prefix in self.fixed_object_module_prefixes):
            raise ValueError(
                "fixed_object_module_prefixes cannot contain an empty prefix"
            )

        type_names = [type_name for type_name, _ in self.runtime_state_exclusions]
        if len(type_names) != len(set(type_names)):
            raise ValueError("runtime_state_exclusions contains a duplicate type")
        for type_name, attributes in self.runtime_state_exclusions:
            if not type_name or not attributes or any(not name for name in attributes):
                raise ValueError(
                    "runtime_state_exclusions requires a type and attribute names"
                )


@dataclass(frozen=True, slots=True)
class FastAPIContractSnapshot:
    """Compact diagnostic metadata plus its inspectable semantic inventory."""

    format: str
    route_count: int
    dependency_count: int
    sha256: str
    inventory: tuple[SemanticValue, ...]


@dataclass(frozen=True, slots=True)
class _PrefixedRouteContext:
    """Add a Starlette ``Mount`` path to a nested FastAPI route context."""

    context: object
    prefix: str

    @property
    def original_route(self) -> object:
        return getattr(self.context, "original_route", self.context)

    @property
    def path(self) -> str | None:
        return _joined_route_path(self.prefix, getattr(self.context, "path", None))

    @property
    def path_format(self) -> str | None:
        return _joined_route_path(
            self.prefix,
            getattr(self.context, "path_format", None),
        )

    @property
    def path_regex(self) -> re.Pattern[str] | None:
        path = self.path
        return compile_path(path)[0] if path is not None else None

    @property
    def param_convertors(self) -> Mapping[str, object]:
        path = self.path
        return compile_path(path)[2] if path is not None else {}

    def __getattr__(self, name: str) -> object:
        return getattr(self.context, name)


def _route_sequence(source: FastAPI | APIRouter | Sequence[object]) -> Sequence[object]:
    if isinstance(source, (FastAPI, APIRouter)):
        return source.routes
    if isinstance(source, (str, bytes)) or not isinstance(source, Sequence):
        raise TypeError("source must be FastAPI, APIRouter or a route sequence")
    return source


def _joined_route_path(prefix: str, path: str | None) -> str | None:
    if path is None:
        return None
    if not prefix:
        return path
    if path == "/":
        return prefix.rstrip("/") or "/"
    return f"{prefix.rstrip('/')}/{path.lstrip('/')}"


def _effective_api_route_contexts(
    source: FastAPI | APIRouter | Sequence[object],
) -> tuple[object, ...]:
    routes = _route_sequence(source)

    def visit(
        nested_routes: Sequence[object],
        *,
        prefix: str = "",
    ) -> tuple[object, ...]:
        if _fastapi_route_contexts is not None:
            candidates = tuple(_fastapi_route_contexts(nested_routes))
        else:  # pragma: no cover - exercised only by older FastAPI versions
            candidates = tuple(
                context
                for route in nested_routes
                for context in (
                    route.effective_route_contexts()
                    if getattr(route, "effective_route_contexts", None) is not None
                    else (route,)
                )
            )

        found: list[object] = []
        for context in candidates:
            original = getattr(context, "original_route", context)
            if isinstance(original, APIRoute):
                found.append(
                    _PrefixedRouteContext(context, prefix) if prefix else context
                )
                continue
            child_routes = getattr(original, "routes", None)
            if isinstance(child_routes, Sequence):
                mount_prefix = _joined_route_path(
                    prefix,
                    getattr(context, "path", None),
                )
                found.extend(visit(child_routes, prefix=mount_prefix or prefix))
        return tuple(found)

    return visit(routes)


def _path_matches(path: str | None, policy: FastAPIContractPolicy) -> bool:
    if path is None or path in policy.exclude_paths:
        return False
    if not policy.include_path_prefixes:
        return True
    return any(
        prefix == "/"
        or path == prefix.rstrip("/")
        or path.startswith(f"{prefix.rstrip('/')}/")
        for prefix in policy.include_path_prefixes
    )


def _application_contract(
    source: FastAPI | APIRouter | Sequence[object],
    serializer: _ContractSerializer,
) -> tuple[SemanticValue, ...]:
    if isinstance(source, FastAPI):
        router = source.router
        overrides = tuple(
            sorted(
                (
                    serializer.callable_fingerprint(original),
                    serializer.callable_fingerprint(replacement),
                )
                for original, replacement in source.dependency_overrides.items()
            )
        )
        return (
            "fastapi",
            source.root_path,
            source.root_path_in_servers,
            router.redirect_slashes,
            source.openapi_version,
            source.separate_input_output_schemas,
            serializer.semantic_config(source.servers),
            serializer.callable_fingerprint(
                getattr(
                    router.default_response_class,
                    "value",
                    router.default_response_class,
                )
            ),
            overrides,
        )
    if isinstance(source, APIRouter):
        return (
            "api-router",
            source.prefix,
            source.redirect_slashes,
            serializer.callable_fingerprint(
                getattr(
                    source.default_response_class,
                    "value",
                    source.default_response_class,
                )
            ),
        )
    return ("route-sequence",)


def callable_semantic_fingerprint(
    value: object | None,
    *,
    policy: FastAPIContractPolicy = FastAPIContractPolicy(),
) -> str | None:
    """Return a deterministic identity plus secret-safe semantic digest."""

    return _ContractSerializer(policy).callable_fingerprint(value)


def fastapi_contract_inventory(
    source: FastAPI | APIRouter | Sequence[object],
    *,
    policy: FastAPIContractPolicy = FastAPIContractPolicy(),
) -> tuple[SemanticValue, ...]:
    """Serialize the complete effective FastAPI route/dependency contract."""

    serializer = _ContractSerializer(policy)
    routes: RouteInventory = tuple(
        serializer.route_contract(context)
        for context in _effective_api_route_contexts(source)
        if _path_matches(getattr(context, "path", None), policy)
    )
    return (
        FASTAPI_CONTRACT_FORMAT,
        _application_contract(source, serializer),
        routes,
    )


def _route_dependency_count(route_contract: tuple[SemanticValue, ...]) -> int:
    if not route_contract or route_contract[0] != "api-route":
        return 0
    callbacks = route_contract[-2]
    dependency_inventory = route_contract[-1]
    return len(dependency_inventory) + sum(
        _route_dependency_count(callback)
        for callback in callbacks
        if isinstance(callback, tuple)
    )


def fastapi_contract_snapshot(
    source: FastAPI | APIRouter | Sequence[object],
    *,
    policy: FastAPIContractPolicy = FastAPIContractPolicy(),
) -> FastAPIContractSnapshot:
    """Build diagnostic route/node counts and an inventory digest for ``source``."""

    inventory = fastapi_contract_inventory(source, policy=policy)
    routes = inventory[-1]
    return FastAPIContractSnapshot(
        format=FASTAPI_CONTRACT_FORMAT,
        route_count=len(routes),
        dependency_count=sum(_route_dependency_count(route) for route in routes),
        sha256=_canonical_digest(inventory),
        inventory=inventory,
    )


__all__ = [
    "DEFAULT_RUNTIME_STATE_EXCLUSIONS",
    "DEFAULT_SENSITIVE_CONFIG_NAMES",
    "DEFAULT_SENSITIVE_CONFIG_SUFFIXES",
    "FASTAPI_CONTRACT_FORMAT",
    "FastAPIContractPolicy",
    "FastAPIContractSnapshot",
    "callable_semantic_fingerprint",
    "fastapi_contract_inventory",
    "fastapi_contract_snapshot",
]
