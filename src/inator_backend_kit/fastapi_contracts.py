"""Deterministic, secret-safe runtime contracts for composed FastAPI apps.

The static scanners in :mod:`inator_backend_kit.architecture_testing` prove
where HTTP adapters live and how they are composed.  This module complements
them by freezing what FastAPI actually compiled: effective routes, response
settings, parameter fields and the complete dependency graph.

Inventories intentionally contain only JSON-compatible semantic values.  They
can therefore be inspected when a ratchet moves, while
:func:`fastapi_contract_snapshot` provides compact route/node counts and a
stable SHA-256 for normal application tests.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from functools import partial
from hashlib import sha256
import inspect
import json
from pathlib import PurePath
import re
from types import UnionType
from typing import ForwardRef, TypeVar, get_args, get_origin
from uuid import UUID

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from fastapi.security.base import SecurityBase
from starlette.routing import compile_path

try:  # FastAPI 0.139+ preserves effective mounted/included route contexts.
    from fastapi.routing import iter_route_contexts as _fastapi_route_contexts
except ImportError:  # pragma: no cover - compatibility with older consumers
    _fastapi_route_contexts = None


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

_PARAMETER_VALUE_FIELD_INFO_NAMES = frozenset(
    {
        "default",
        "default_factory",
        "example",
        "examples",
        "json_schema_extra",
        "openapi_examples",
    }
)
_PARAMETER_CATEGORIES = (
    "path_params",
    "query_params",
    "header_params",
    "cookie_params",
    "body_params",
)
_ADDRESS_RE = re.compile(r" at 0x[0-9a-fA-F]+")


SemanticValue = object
RouteInventory = tuple[tuple[SemanticValue, ...], ...]


@dataclass(frozen=True, slots=True)
class FastAPIContractPolicy:
    """Controls route selection, secret detection and reviewed state ignores.

    ``runtime_state_exclusions`` is deliberately exact: each entry names one
    fully qualified type and the mutable attributes that must not participate
    in a contract.  Fixed configuration, including private attributes, stays
    frozen.  Applications should add an exclusion only with a regression that
    proves real dependency use changes the excluded state but not the digest.
    ``fixed_object_module_prefixes`` selects application-owned object state;
    external framework objects remain opaque unless explicitly selected.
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
    """A compact ratchet plus the inspectable semantic inventory behind it."""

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


def _symbol_name(value: object | None) -> str | None:
    if value is None:
        return None
    module = getattr(value, "__module__", None)
    qualname = getattr(value, "__qualname__", None)
    if isinstance(module, str) and isinstance(qualname, str):
        return f"{module}.{qualname}"
    value_type = type(value)
    return f"{value_type.__module__}.{value_type.__qualname__}"


def _canonical_digest(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode()
    return sha256(payload).hexdigest()


def _stable_text(value: object) -> str:
    rendered = str(value)
    if _ADDRESS_RE.search(rendered):
        return _symbol_name(value) or type(value).__name__
    return rendered


def _instance_state_items(value: object) -> tuple[tuple[str, object], ...]:
    """Read ``__dict__`` and slots without evaluating arbitrary properties."""

    state: dict[str, object] = {}
    try:
        attributes = object.__getattribute__(value, "__dict__")
    except AttributeError, TypeError:
        attributes = None
    if isinstance(attributes, Mapping):
        state.update(
            (name, item) for name, item in attributes.items() if isinstance(name, str)
        )

    for cls in type(value).__mro__:
        slots = cls.__dict__.get("__slots__", ())
        if isinstance(slots, str):
            slots = (slots,)
        for name in slots:
            if not isinstance(name, str) or name in {"__dict__", "__weakref__"}:
                continue
            try:
                state[name] = object.__getattribute__(value, name)
            except AttributeError:
                continue

    return tuple(sorted(state.items()))


def _unwrap_partial(value: object) -> object:
    while isinstance(value, partial):
        value = value.func
    try:
        return inspect.unwrap(value)
    except TypeError, ValueError:
        return value


def _callable_kinds(value: object | None) -> tuple[bool, bool, bool]:
    if value is None:
        return False, False, False
    target = _unwrap_partial(value)
    if inspect.isclass(target):
        return False, False, False

    candidates = [target]
    call = getattr(type(target), "__call__", None)
    if call is not None:
        candidates.append(_unwrap_partial(call))
    return (
        any(inspect.isgeneratorfunction(candidate) for candidate in candidates),
        any(inspect.isasyncgenfunction(candidate) for candidate in candidates),
        any(inspect.iscoroutinefunction(candidate) for candidate in candidates),
    )


class _ContractSerializer:
    def __init__(self, policy: FastAPIContractPolicy) -> None:
        self.policy = policy
        self.runtime_state_exclusions = dict(policy.runtime_state_exclusions)

    def is_fixed_config_instance(self, value: object) -> bool:
        type_name = _symbol_name(type(value)) or ""
        if type_name in self.runtime_state_exclusions:
            return True
        module = type(value).__module__
        return any(
            module == prefix.rstrip(".")
            or module.startswith(prefix if prefix.endswith(".") else f"{prefix}.")
            for prefix in self.policy.fixed_object_module_prefixes
        )

    def is_sensitive_name(self, name: str | None) -> bool:
        if name is None:
            return False
        normalized = name.lower().replace("-", "_")
        return normalized in self.policy.sensitive_names or normalized.endswith(
            self.policy.sensitive_suffixes
        )

    def semantic_config(
        self,
        value: object,
        *,
        field_name: str | None = None,
        seen: frozenset[int] = frozenset(),
    ) -> SemanticValue:
        if self.is_sensitive_name(field_name):
            if callable(value):
                return (
                    "redacted-callable",
                    self.callable_fingerprint(value, seen=seen),
                )
            return ("redacted", _symbol_name(type(value)))
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            return ("float", value.hex())
        if isinstance(value, bytes):
            return ("bytes", len(value), sha256(value).hexdigest())
        if isinstance(value, Decimal):
            return ("decimal", str(value))
        if isinstance(value, UUID):
            return ("uuid", str(value))
        if isinstance(value, (datetime, date, time)):
            return (type(value).__name__, value.isoformat())
        if isinstance(value, PurePath):
            return ("path", value.as_posix())
        if isinstance(value, re.Pattern):
            return ("pattern", value.pattern, value.flags)
        if isinstance(value, Enum):
            return (
                "enum",
                _symbol_name(type(value)),
                self.semantic_config(value.value, seen=seen),
            )
        if isinstance(value, type):
            return ("type", _symbol_name(value))
        if "secret" in type(value).__name__.lower():
            return ("redacted", _symbol_name(type(value)))
        if callable(value):
            return ("callable", self.callable_fingerprint(value, seen=seen))

        value_id = id(value)
        if value_id in seen:
            return ("cycle", _symbol_name(value))
        nested_seen = seen | {value_id}

        if isinstance(value, Mapping):
            normalized_items = (
                (
                    self.semantic_config(key, seen=nested_seen),
                    self.semantic_config(
                        item,
                        field_name=key if isinstance(key, str) else None,
                        seen=nested_seen,
                    ),
                )
                for key, item in value.items()
            )
            return ("mapping", tuple(sorted(normalized_items, key=repr)))
        if isinstance(value, (list, tuple)):
            return (
                type(value).__name__,
                tuple(self.semantic_config(item, seen=nested_seen) for item in value),
            )
        if isinstance(value, (set, frozenset)):
            items = tuple(
                self.semantic_config(item, seen=nested_seen) for item in value
            )
            return (type(value).__name__, tuple(sorted(items, key=repr)))
        if is_dataclass(value) and not isinstance(value, type):
            return (
                "dataclass",
                _symbol_name(type(value)),
                tuple(
                    (
                        data_field.name,
                        self.semantic_config(
                            object.__getattribute__(value, data_field.name),
                            field_name=data_field.name,
                            seen=nested_seen,
                        ),
                    )
                    for data_field in fields(value)
                ),
            )

        state = (
            self.object_state(value, seen=nested_seen)
            if self.is_fixed_config_instance(value)
            else ()
        )
        if state:
            return ("object", _symbol_name(type(value)), state)
        return ("opaque", _symbol_name(value))

    def object_state(
        self,
        value: object,
        *,
        seen: frozenset[int],
    ) -> tuple[tuple[str, SemanticValue], ...]:
        ignored = self.runtime_state_exclusions.get(
            _symbol_name(type(value)) or "",
            frozenset(),
        )
        return tuple(
            (
                name,
                self.semantic_config(item, field_name=name, seen=seen),
            )
            for name, item in _instance_state_items(value)
            if name not in ignored and not name.startswith("__")
        )

    def function_semantic_config(
        self,
        function: object,
        *,
        seen: frozenset[int],
    ) -> tuple[SemanticValue, ...]:
        defaults = getattr(function, "__defaults__", None) or ()
        code = function.__code__
        positional_names = code.co_varnames[: code.co_argcount]
        default_names = positional_names[-len(defaults) :] if defaults else ()
        positional_defaults = tuple(
            (
                name,
                self.function_default_config(
                    default,
                    parameter_name=name,
                    seen=seen,
                ),
            )
            for name, default in zip(default_names, defaults, strict=True)
        )
        keyword_defaults = tuple(
            (
                name,
                self.function_default_config(
                    default,
                    parameter_name=name,
                    seen=seen,
                ),
            )
            for name, default in sorted(
                (getattr(function, "__kwdefaults__", None) or {}).items()
            )
        )
        closure_entries: list[tuple[str, SemanticValue]] = []
        for name, cell in zip(
            code.co_freevars,
            getattr(function, "__closure__", None) or (),
            strict=True,
        ):
            try:
                cell_value = cell.cell_contents
            except ValueError:
                normalized: SemanticValue = ("empty-cell",)
            else:
                normalized = self.semantic_config(
                    cell_value,
                    field_name=name,
                    seen=seen,
                )
            closure_entries.append((name, normalized))
        return (
            positional_defaults,
            keyword_defaults,
            tuple(closure_entries),
            _callable_kinds(function),
        )

    def function_default_config(
        self,
        value: object,
        *,
        parameter_name: str,
        seen: frozenset[int],
    ) -> SemanticValue:
        value_module = type(value).__module__
        if value_module == "fastapi.params" or value_module == "pydantic.fields":
            # FastAPI's compiled ModelField/Dependant graph below owns the full
            # marker contract.  Rewalking the raw marker here would both
            # duplicate it and lose the public alias needed for redaction.
            return ("compiled-parameter-marker", _symbol_name(type(value)))
        return self.semantic_config(
            value,
            field_name=parameter_name,
            seen=seen,
        )

    def callable_fingerprint(
        self,
        value: object | None,
        *,
        seen: frozenset[int] = frozenset(),
    ) -> str | None:
        if value is None:
            return None
        identity = _symbol_name(value)
        value_id = id(value)
        if value_id in seen:
            payload: SemanticValue = ("cycle", identity)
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
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            )
        elif isinstance(value, partial):
            nested_seen = seen | {value_id}
            payload = (
                "partial",
                self.callable_fingerprint(value.func, seen=nested_seen),
                self.semantic_config(value.args, seen=nested_seen),
                self.semantic_config(value.keywords or {}, seen=nested_seen),
            )
        elif inspect.ismethod(value):
            nested_seen = seen | {value_id}
            payload = (
                "bound-method",
                identity,
                self.function_semantic_config(value.__func__, seen=nested_seen),
                self.semantic_config(
                    value.__self__,
                    field_name="bound_self",
                    seen=nested_seen,
                ),
            )
        elif inspect.isfunction(value):
            payload = (
                "function",
                identity,
                self.function_semantic_config(value, seen=seen | {value_id}),
            )
        elif inspect.isclass(value):
            payload = ("class", identity)
        elif inspect.isbuiltin(value):
            payload = ("builtin", identity)
        else:
            state = (
                self.object_state(value, seen=seen | {value_id})
                if self.is_fixed_config_instance(value)
                else ()
            )
            payload = (
                "callable-object",
                identity,
                state or ("opaque",),
                _callable_kinds(value),
            )
        return f"{identity}#{_canonical_digest(payload)}"

    def annotation_contract(self, annotation: object) -> SemanticValue:
        origin = get_origin(annotation)
        if origin is not None:
            return (
                "generic",
                self.annotation_contract(origin),
                tuple(
                    self.annotation_contract(argument)
                    for argument in get_args(annotation)
                ),
            )
        if isinstance(annotation, type):
            return ("type", _symbol_name(annotation))
        if isinstance(annotation, TypeVar):
            return (
                "type-var",
                annotation.__name__,
                self.annotation_contract(annotation.__bound__)
                if annotation.__bound__ is not None
                else None,
                tuple(
                    self.annotation_contract(item)
                    for item in annotation.__constraints__
                ),
            )
        if isinstance(annotation, ForwardRef):
            return ("forward-ref", annotation.__forward_arg__)
        if annotation is None or isinstance(annotation, (bool, int, str)):
            return annotation
        if isinstance(annotation, UnionType):
            return tuple(
                self.annotation_contract(item) for item in get_args(annotation)
            )
        return ("annotation", _symbol_name(annotation), _stable_text(annotation))

    def parameter_value_name(self, field: object) -> str:
        candidates = (
            getattr(field, "alias", None),
            getattr(field, "name", None),
            getattr(field.field_info, "serialization_alias", None),
            getattr(field.field_info, "validation_alias", None),
        )
        for candidate in candidates:
            if isinstance(candidate, str) and self.is_sensitive_name(candidate):
                return candidate
        name = getattr(field, "name", None)
        return name if isinstance(name, str) else "parameter"

    def field_info_value(
        self,
        field: object,
        name: str,
        value: object,
    ) -> SemanticValue:
        if name in {"annotation", "_original_annotation"}:
            return self.annotation_contract(value)
        parameter_name = self.parameter_value_name(field)
        if name == "_attributes_set" and isinstance(value, Mapping):
            entries = (
                (
                    self.semantic_config(key),
                    self.semantic_config(
                        item,
                        field_name=(
                            parameter_name
                            if key in _PARAMETER_VALUE_FIELD_INFO_NAMES
                            else key
                            if isinstance(key, str)
                            else None
                        ),
                    ),
                )
                for key, item in value.items()
            )
            return ("mapping", tuple(sorted(entries, key=repr)))
        return self.semantic_config(
            value,
            field_name=(
                parameter_name if name in _PARAMETER_VALUE_FIELD_INFO_NAMES else name
            ),
        )

    def field_info_contract(self, field: object) -> tuple[SemanticValue, ...]:
        field_info = field.field_info
        data = field_info.asdict()
        attributes = data.get("attributes", {})
        instance_attributes = _instance_state_items(field_info)
        return (
            _symbol_name(field_info),
            self.annotation_contract(data.get("annotation")),
            self.semantic_config(data.get("metadata", ())),
            tuple(
                (name, self.field_info_value(field, name, value))
                for name, value in sorted(attributes.items())
            ),
            (
                "instance-state",
                tuple(
                    (name, self.field_info_value(field, name, value))
                    for name, value in instance_attributes
                ),
            ),
        )

    def model_field_contract(self, field: object | None) -> SemanticValue:
        if field is None:
            return None
        field_info = field.field_info
        parameter_name = self.parameter_value_name(field)
        if field_info.default_factory is not None:
            default_contract: SemanticValue = (
                "factory",
                self.semantic_config(
                    field_info.default_factory,
                    field_name=parameter_name,
                ),
            )
        else:
            default_contract = self.semantic_config(
                field_info.default,
                field_name=parameter_name,
            )
        required = field_info.is_required()
        return (
            _symbol_name(field),
            field.name,
            field.alias,
            required,
            field.mode,
            self.annotation_contract(field_info.annotation),
            default_contract,
            self.field_info_contract(field),
        )

    def compiled_parameter_inventory(
        self,
        dependant: object,
    ) -> tuple[tuple[SemanticValue, ...], ...]:
        return tuple(
            (
                category,
                tuple(
                    self.model_field_contract(field)
                    for field in getattr(dependant, category)
                ),
            )
            for category in _PARAMETER_CATEGORIES
        )

    def is_security_scheme(self, call: object | None) -> bool:
        return isinstance(_unwrap_partial(call), SecurityBase) if call else False

    def dependency_uses_scopes(
        self,
        dependant: object,
        *,
        ancestors: frozenset[int] = frozenset(),
    ) -> bool:
        dependant_id = id(dependant)
        if dependant_id in ancestors:
            return False
        if getattr(dependant, "own_oauth_scopes", None):
            return True
        if getattr(dependant, "security_scopes_param_name", None) is not None:
            return True
        if self.is_security_scheme(getattr(dependant, "call", None)):
            return True
        nested = ancestors | {dependant_id}
        return any(
            self.dependency_uses_scopes(child, ancestors=nested)
            for child in getattr(dependant, "dependencies", ())
        )

    @staticmethod
    def effective_oauth_scopes(dependant: object) -> tuple[str, ...]:
        effective = list(getattr(dependant, "parent_oauth_scopes", None) or ())
        for scope in getattr(dependant, "own_oauth_scopes", None) or ():
            if scope not in effective:
                effective.append(scope)
        return tuple(effective)

    def dependency_inventory(
        self,
        dependant: object,
        *,
        parent_path: tuple[tuple[int, str | None], ...] = (),
        ancestors: frozenset[int] = frozenset(),
    ) -> tuple[tuple[SemanticValue, ...], ...]:
        dependant_id = id(dependant)
        if dependant_id in ancestors:
            return ((parent_path, "dependency-cycle"),)

        call = getattr(dependant, "call", None)
        is_gen, is_async_gen, is_coroutine = _callable_kinds(call)
        declared_scope = getattr(dependant, "scope", None)
        computed_scope = declared_scope or (
            "request" if is_gen or is_async_gen else None
        )
        own_scopes = getattr(dependant, "own_oauth_scopes", None)
        parent_scopes = getattr(dependant, "parent_oauth_scopes", None)
        effective_scopes = self.effective_oauth_scopes(dependant)
        uses_scopes = self.dependency_uses_scopes(dependant)
        fingerprint = self.callable_fingerprint(call)
        inventory: list[tuple[SemanticValue, ...]] = [
            (
                parent_path,
                fingerprint,
                getattr(dependant, "name", None),
                getattr(dependant, "use_cache", True),
                declared_scope,
                computed_scope,
                getattr(dependant, "path", None),
                (
                    getattr(dependant, "request_param_name", None),
                    getattr(dependant, "websocket_param_name", None),
                    getattr(dependant, "http_connection_param_name", None),
                    getattr(dependant, "response_param_name", None),
                    getattr(dependant, "background_tasks_param_name", None),
                    getattr(dependant, "security_scopes_param_name", None),
                ),
                None if own_scopes is None else tuple(own_scopes),
                None if parent_scopes is None else tuple(parent_scopes),
                effective_scopes,
                (
                    is_gen,
                    is_async_gen,
                    is_coroutine,
                    self.is_security_scheme(call),
                    uses_scopes,
                ),
                (
                    fingerprint,
                    tuple(sorted(set(effective_scopes))) if uses_scopes else (),
                    computed_scope or "",
                ),
                self.compiled_parameter_inventory(dependant),
            )
        ]
        nested_ancestors = ancestors | {dependant_id}
        for index, dependency in enumerate(getattr(dependant, "dependencies", ())):
            path = (*parent_path, (index, getattr(dependency, "name", None)))
            inventory.extend(
                self.dependency_inventory(
                    dependency,
                    parent_path=path,
                    ancestors=nested_ancestors,
                )
            )
        return tuple(inventory)

    @staticmethod
    def resolved_response_class(route: object) -> object:
        response_class = getattr(route, "response_class", None)
        return getattr(response_class, "value", response_class)

    def callback_contract(
        self,
        callback: object,
        *,
        ancestors: frozenset[int],
    ) -> tuple[SemanticValue, ...]:
        if isinstance(callback, APIRoute):
            return self.route_contract(callback, ancestors=ancestors)
        return (
            "callback-route",
            _symbol_name(callback),
            getattr(callback, "path", None),
            getattr(callback, "name", None),
        )

    def route_contract(
        self,
        route: object,
        *,
        ancestors: frozenset[int] = frozenset(),
    ) -> tuple[SemanticValue, ...]:
        original = getattr(route, "original_route", route)
        original_id = id(original)
        if original_id in ancestors:
            return ("route-cycle", _symbol_name(original))

        response_class = self.resolved_response_class(route)
        path_regex = getattr(route, "path_regex", None)
        callbacks = getattr(route, "callbacks", None) or ()
        nested_ancestors = ancestors | {original_id}
        response_fields = getattr(route, "response_fields", None) or {}
        return (
            "api-route",
            _symbol_name(type(original)),
            getattr(route, "path", None),
            getattr(route, "path_format", None),
            getattr(path_regex, "pattern", None),
            getattr(path_regex, "flags", None),
            self.semantic_config(getattr(route, "param_convertors", {})),
            tuple(sorted(getattr(route, "methods", None) or ())),
            getattr(route, "name", None),
            getattr(route, "unique_id", None),
            getattr(route, "operation_id", None),
            self.semantic_config(getattr(route, "status_code", None)),
            self.semantic_config(tuple(getattr(route, "tags", None) or ())),
            getattr(route, "include_in_schema", None),
            getattr(route, "summary", None),
            getattr(route, "description", None),
            getattr(route, "response_description", None),
            getattr(route, "deprecated", None),
            self.semantic_config(getattr(route, "strict_content_type", None)),
            getattr(route, "is_json_stream", None),
            getattr(route, "is_sse_stream", None),
            getattr(route, "_embed_body_fields", None),
            _symbol_name(response_class),
            getattr(response_class, "media_type", None),
            self.callable_fingerprint(getattr(route, "endpoint", None)),
            self.annotation_contract(getattr(route, "response_model", None)),
            getattr(route, "response_model_by_alias", None),
            self.semantic_config(getattr(route, "response_model_include", None)),
            self.semantic_config(getattr(route, "response_model_exclude", None)),
            getattr(route, "response_model_exclude_unset", None),
            getattr(route, "response_model_exclude_defaults", None),
            getattr(route, "response_model_exclude_none", None),
            self.semantic_config(getattr(route, "responses", None)),
            self.semantic_config(getattr(route, "openapi_extra", None)),
            self.callable_fingerprint(
                getattr(route, "generate_unique_id_function", None)
            ),
            self.model_field_contract(getattr(route, "response_field", None)),
            self.model_field_contract(getattr(route, "body_field", None)),
            tuple(
                (
                    self.semantic_config(status),
                    self.model_field_contract(field),
                )
                for status, field in sorted(
                    response_fields.items(), key=lambda item: str(item[0])
                )
            ),
            tuple(
                self.callback_contract(callback, ancestors=nested_ancestors)
                for callback in callbacks
            ),
            self.dependency_inventory(getattr(route, "dependant")),
        )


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
    """Build the exact route/node-count and SHA-256 ratchet for ``source``."""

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
