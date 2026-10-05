"""OpenAPI responses for the errors raised before a route's handler runs.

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
documents is left as the application wrote it.

An application marks its own dependency the same way::

    declare_dependency_error_responses(
        require_enabled_feature,
        DependencyErrorResponse(403, "The feature is disabled", codes=("feature_disabled",)),
    )
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, TypeVar

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

from .http_error_responses import _canonical_detail_schema
from .request_body_limits import (
    REQUEST_BODY_TIMEOUT,
    REQUEST_BODY_TOO_LARGE,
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
    """One refusal a dependency answers instead of running the handler.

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
    dependency, then lists them in the OpenAPI document. Declaring again
    replaces the earlier declaration.
    """

    if not responses or any(
        not isinstance(response, DependencyErrorResponse) for response in responses
    ):
        raise TypeError("declare at least one DependencyErrorResponse")
    setattr(dependency, _DECLARED_ATTRIBUTE, tuple(responses))
    return dependency


def _declared_responses(dependant: Dependant) -> Iterator[DependencyErrorResponse]:
    """What the dependencies under ``dependant`` declare, each dependency once."""

    seen: set[int] = set()
    pending = list(dependant.dependencies)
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
    if limits.idle_timeout_seconds is not None or limits.total_timeout_seconds is not None:
        responses.append(
            DependencyErrorResponse(
                408,
                "The request body was not received in time",
                codes=(REQUEST_BODY_TIMEOUT,),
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
                        "detail": details[0] if len(details) == 1 else {"anyOf": details}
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
    the operation already documents is not touched, so running this twice
    changes nothing.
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
            documented.setdefault(str(status), _openapi_response(responses))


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
    "DependencyErrorResponse",
    "declare_dependency_error_responses",
    "install_dependency_error_responses",
    "publish_dependency_error_responses",
]
