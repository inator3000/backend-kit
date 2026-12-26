"""OpenAPI responses for the refusals a route does not declare itself.

``application_error_responses`` publishes the codes a route's use case can
raise. The statuses a caller meets first were in no contract: 401 from the
dependency that authenticates it, 400/403/404 from the one that resolves its
workspace and role, 429 from a rate limiter, 413 and 408 from the request-body
cap. A client that branches on the status (stop on a 4xx, retry later on a
429) could not learn them from the document.

Each kit dependency declares the responses it can raise.
``setup_inator_app`` then completes the application's OpenAPI document: an
operation gets the responses of the dependencies it actually runs, and the
body-cap responses when it reads a request body. A status the route already
documents keeps its description and body schema and lists the refusals next
to them.

An application marks its own dependency the same way::

    declare_dependency_error_responses(
        require_enabled_feature,
        DependencyErrorResponse(403, "The feature is disabled", codes=("feature_disabled",)),
    )

A route handler that refuses a request itself is declared the same way, with
the handler in place of the dependency. The kit's own routes (sign-in, API
tokens, invites) do this for every refusal they raise, since an application
cannot add ``responses=`` to a route it does not declare.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, TypeVar

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

from .http_error_responses import _canonical_detail_schema
from .http_errors import DATABASE_BUSY_CODE, DATABASE_BUSY_MESSAGE
from .pagination import CURSOR_ERROR_CODES, CURSOR_ERROR_MESSAGE
from .request_body_limits import (
    REQUEST_BODY_TIMEOUT,
    REQUEST_BODY_TOO_LARGE,
    REQUEST_CAPACITY_BUSY,
    RequestBodyLimits,
    _ENDPOINT_LIMIT_ATTRIBUTE,
)

try:
    # FastAPI keeps an included router as one lazy route; this resolves it
    # into the routes the document is built from.
    from fastapi.routing import iter_route_contexts as _route_contexts
except ImportError:  # pragma: no cover - FastAPI that flattens included routers
    _route_contexts = None

_DECLARED_ATTRIBUTE = "__inator_dependency_error_responses__"
_Dependency = TypeVar("_Dependency", bound=Callable[..., Any])


@dataclass(frozen=True, slots=True)
class DependencyErrorResponse:
    """One refusal a dependency, or a route's handler, answers a request with.

    ``codes`` are the ``detail.code`` values of a canonical
    ``{"detail": {"code", "message", "params"}}`` body; without codes the
    body is ``{"detail": "<message>"}``. ``headers`` maps each response
    header the refusal carries to its description. ``except_methods`` names
    the HTTP methods the dependency never refuses this way, for a check
    that only guards writes.
    """

    status_code: int
    description: str
    codes: tuple[str, ...] = ()
    headers: Mapping[str, str] = field(default_factory=dict)
    except_methods: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if (
            isinstance(self.status_code, bool)
            or not isinstance(self.status_code, int)
            or not 400 <= self.status_code <= 599
        ):
            raise ValueError("status_code must be an HTTP error status")
        if not isinstance(self.description, str) or not self.description:
            raise ValueError("description must not be empty")
        if isinstance(self.codes, str):
            raise ValueError("codes must be a collection of code strings")
        object.__setattr__(self, "codes", tuple(self.codes))
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))
        if isinstance(self.except_methods, str):
            raise ValueError("except_methods must be a collection of HTTP methods")
        object.__setattr__(
            self,
            "except_methods",
            frozenset(method.upper() for method in self.except_methods),
        )


def declare_dependency_error_responses(
    dependency: _Dependency,
    *responses: DependencyErrorResponse,
) -> _Dependency:
    """Record the refusals ``dependency`` can raise, and return it unchanged.

    Every route that runs the dependency, directly or through another
    dependency, then lists them in the OpenAPI document. ``dependency`` may
    also be a route's handler function: that route then lists what the
    handler itself refuses. Declaring again replaces the earlier declaration.
    """

    if not responses or any(
        not isinstance(response, DependencyErrorResponse) for response in responses
    ):
        raise TypeError("declare at least one DependencyErrorResponse")
    setattr(dependency, _DECLARED_ATTRIBUTE, tuple(responses))
    return dependency


def _declared_responses(dependant: Dependant) -> Iterator[DependencyErrorResponse]:
    """What a route's handler and its dependencies declare, each of them once."""

    seen: set[int] = set()
    pending = [dependant]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        declared = getattr(current.call, _DECLARED_ATTRIBUTE, ())
        if isinstance(declared, tuple):
            yield from (
                response
                for response in declared
                if isinstance(response, DependencyErrorResponse)
            )
        pending.extend(current.dependencies)


def _documented_routes(app: FastAPI) -> Iterator[Any]:
    """The API routes FastAPI builds the document from, in its order."""

    routes = app.routes if _route_contexts is None else _route_contexts(app.routes)
    for route in routes:
        if (
            isinstance(getattr(route, "original_route", route), APIRoute)
            and route.include_in_schema
        ):
            yield route


def _body_limit_responses(
    route: Any,
    limits: RequestBodyLimits,
) -> tuple[DependencyErrorResponse, ...]:
    max_bytes = getattr(route.endpoint, _ENDPOINT_LIMIT_ATTRIBUTE, None)
    if max_bytes is None:
        max_bytes = limits.default_max_bytes
    responses = [
        DependencyErrorResponse(
            413,
            f"The request body is larger than {max_bytes} bytes",
            codes=(REQUEST_BODY_TOO_LARGE,),
        )
    ]
    if (
        limits.idle_timeout_seconds is not None
        or limits.total_timeout_seconds is not None
    ):
        responses.append(
            DependencyErrorResponse(
                408,
                "The request body was not received in time",
                codes=(REQUEST_BODY_TIMEOUT,),
            )
        )
    if limits.max_held_bytes is not None or limits.max_parsed_bytes is not None:
        responses.append(
            DependencyErrorResponse(
                503,
                "The server is busy with other large requests",
                codes=(REQUEST_CAPACITY_BUSY,),
                headers={"Retry-After": "Seconds to wait before trying again"},
            )
        )
    return tuple(responses)


def _openapi_response(responses: list[DependencyErrorResponse]) -> dict[str, Any]:
    descriptions = sorted({response.description for response in responses})
    codes = sorted({code for response in responses for code in response.codes})
    details: list[dict[str, Any]] = []
    if any(not response.codes for response in responses):
        details.append({"type": "string"})
    if codes:
        details.append(_canonical_detail_schema(codes))
    rendered: dict[str, Any] = {
        "description": "; ".join(descriptions),
        "content": {
            "application/json": {
                "schema": {
                    "type": "object",
                    "required": ["detail"],
                    "properties": {
                        "detail": details[0]
                        if len(details) == 1
                        else {"anyOf": details}
                    },
                }
            }
        },
    }
    headers = {
        name: description
        for response in responses
        for name, description in response.headers.items()
    }
    if headers:
        rendered["headers"] = {
            name: {"description": description, "schema": {"type": "string"}}
            for name, description in sorted(headers.items())
        }
    return rendered


def _detail_envelope(schema: Any) -> list[dict[str, Any]] | None:
    """The ``detail`` alternatives of a ``{"detail": ...}`` body schema.

    None for any other schema (a ``$ref`` to the application's own model, a
    body with more properties): that one is kept whole.
    """

    if not isinstance(schema, dict) or set(schema) != {
        "type",
        "required",
        "properties",
    }:
        return None
    properties = schema["properties"]
    if schema["type"] != "object" or schema["required"] != ["detail"]:
        return None
    if not isinstance(properties, dict) or set(properties) != {"detail"}:
        return None
    detail = properties["detail"]
    if not isinstance(detail, dict):
        return None
    alternatives = detail.get("anyOf") if set(detail) == {"anyOf"} else [detail]
    return list(alternatives) if isinstance(alternatives, list) else None


def _canonical_codes(detail: dict[str, Any]) -> list[str] | None:
    """The codes of a canonical ``{"code", "message", "params"}`` detail."""

    try:
        codes = detail["properties"]["code"]["enum"]
    except KeyError, TypeError:
        return None
    if not isinstance(codes, list) or detail != _canonical_detail_schema(codes):
        return None
    return codes


def _merged_details(details: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One of each alternative; canonical details become one with every code."""

    codes: set[str] = set()
    merged: list[dict[str, Any]] = []
    canonical_at: int | None = None
    for detail in details:
        detail_codes = _canonical_codes(detail)
        if detail_codes is not None:
            codes.update(detail_codes)
            if canonical_at is None:
                canonical_at = len(merged)
                merged.append(detail)
        elif detail not in merged:
            merged.append(detail)
    if canonical_at is not None:
        merged[canonical_at] = _canonical_detail_schema(sorted(codes))
    return merged


def _add_to_documented_response(
    existing: dict[str, Any],
    rendered: dict[str, Any],
    responses: list[DependencyErrorResponse],
) -> None:
    """List the dependency refusals in an entry the application documented.

    The application's description and body schema stay; the refusals become
    an alternative next to them. An entry that describes no JSON body gets
    none: the document would otherwise claim the dependency's shape for the
    application's own answers with that status. Adding twice changes nothing.
    """

    codes = sorted({code for response in responses for code in response.codes})
    addition = rendered["description"] + (f" ({', '.join(codes)})" if codes else "")
    description = existing.get("description") or ""
    if addition in description:
        return
    existing["description"] = f"{description}; {addition}" if description else addition

    for name, header in rendered.get("headers", {}).items():
        existing.setdefault("headers", {}).setdefault(name, header)

    content = existing.get("content")
    media = content.get("application/json") if isinstance(content, dict) else None
    schema = media.get("schema") if isinstance(media, dict) else None
    if not isinstance(schema, dict):
        return
    refusal = rendered["content"]["application/json"]["schema"]
    own_details = _detail_envelope(schema)
    if own_details is not None:
        details = _merged_details(own_details + (_detail_envelope(refusal) or []))
        merged = dict(refusal)
        merged["properties"] = {
            "detail": details[0] if len(details) == 1 else {"anyOf": details}
        }
        media["schema"] = merged
    elif set(schema) == {"anyOf"} and isinstance(schema["anyOf"], list):
        media["schema"] = {"anyOf": [*schema["anyOf"], refusal]}
    else:
        media["schema"] = {"anyOf": [schema, refusal]}


CURSOR_ERROR_RESPONSE = DependencyErrorResponse(
    400, CURSOR_ERROR_MESSAGE, codes=CURSOR_ERROR_CODES
)
"""The 400 ``setup_inator_app`` answers a refused page cursor with.

Declare it on the dependency or handler that decodes a cursor
(``declare_dependency_error_responses``), or use ``cursor_error_responses``
in the route's ``responses=``.
"""


DATABASE_BUSY_RESPONSE = DependencyErrorResponse(
    503,
    DATABASE_BUSY_MESSAGE,
    codes=(DATABASE_BUSY_CODE,),
    headers={"Retry-After": "Seconds to wait before retrying"},
)
"""The 503 ``setup_inator_app`` answers a statement PostgreSQL cut off or
rolled back so that a retry can succeed with: a timeout
(``EngineConfig(statement_timeout_seconds=...)``, ``lock_timeout``), a
deadlock's victim or a serialization failure.

A deadlock needs no timeout, so every application on PostgreSQL declares it on
its session dependency, and every route that runs the dependency lists it. It
is not listed by default, so that no application's OpenAPI document changes in
a patch release::

    declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)
"""


def cursor_error_responses(
    responses: Mapping[int | str, dict[str, Any]] | None = None,
) -> dict[int | str, dict[str, Any]]:
    """``responses`` plus the 400 of a refused page cursor, for ``responses=``.

    A route that decodes a cursor answers ``CURSOR_ERROR_CODES`` with 400
    through the kit's handler. Pass the route's own entries, such as
    ``application_error_responses(...)``: a 400 already there keeps its
    description and codes and gets the cursor codes in the same enum. The
    argument is not modified.
    """

    merged: dict[int | str, dict[str, Any]] = copy.deepcopy(dict(responses or {}))
    rendered = _openapi_response([CURSOR_ERROR_RESPONSE])
    key: int | str = "400" if "400" in merged and 400 not in merged else 400
    existing = merged.setdefault(key, rendered)
    if existing is not rendered and isinstance(existing, dict):
        _add_to_documented_response(existing, rendered, [CURSOR_ERROR_RESPONSE])
    return merged


def publish_dependency_error_responses(
    app: FastAPI,
    document: dict[str, Any],
    *,
    request_body_limits: RequestBodyLimits | None = None,
) -> None:
    """Add the declared refusals of each route to its operation in ``document``.

    ``request_body_limits`` is the policy installed on ``app``; with it, an
    operation that reads a request body also lists the body cap's 413 (with
    the route's own limit) and, when a body timeout is set, its 408. A status
    the operation already documents keeps its description and body schema
    and lists the refusals next to them. Running this twice changes nothing.
    """

    paths = document.get("paths")
    if not isinstance(paths, dict):
        return
    # As in FastAPI's own document, the last route of a path and method wins.
    routes: dict[tuple[str, str], Any] = {}
    for route in _documented_routes(app):
        for method in route.methods:
            routes[(route.path_format, method.lower())] = route

    for (path, method), route in routes.items():
        operation = paths.get(path, {}).get(method)
        if not isinstance(operation, dict):
            continue
        by_status: dict[int, list[DependencyErrorResponse]] = {}
        for response in _declared_responses(route.dependant):
            if method.upper() not in response.except_methods:
                by_status.setdefault(response.status_code, []).append(response)
        if request_body_limits is not None and "requestBody" in operation:
            for response in _body_limit_responses(route, request_body_limits):
                by_status.setdefault(response.status_code, []).append(response)
        documented = operation.setdefault("responses", {})
        for status, responses in sorted(by_status.items()):
            rendered = _openapi_response(responses)
            existing = documented.setdefault(str(status), rendered)
            if isinstance(existing, dict) and existing != rendered:
                _add_to_documented_response(existing, rendered, responses)


def install_dependency_error_responses(
    app: FastAPI,
    *,
    request_body_limits: RequestBodyLimits | None = None,
) -> None:
    """Make ``app.openapi()`` and the served document list dependency refusals.

    Wraps the application's document builder, whichever it is, so routes
    added later are covered; ``setup_inator_app`` calls this.
    """

    build = app.openapi
    completed: dict[str, Any] | None = None

    def openapi() -> dict[str, Any]:
        nonlocal completed
        document = build()
        if document is not completed:
            publish_dependency_error_responses(
                app, document, request_body_limits=request_body_limits
            )
            completed = document
        return document

    app.openapi = openapi  # type: ignore[method-assign]


__all__ = [
    "CURSOR_ERROR_RESPONSE",
    "DATABASE_BUSY_RESPONSE",
    "DependencyErrorResponse",
    "cursor_error_responses",
    "declare_dependency_error_responses",
    "install_dependency_error_responses",
    "publish_dependency_error_responses",
]
