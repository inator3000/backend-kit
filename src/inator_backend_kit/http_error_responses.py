"""OpenAPI ``responses=`` for the application errors a route can return.

Without it a route's published contract lists only its success status and
FastAPI's 422, while the application error handler answers 400, 404, 409,
502 and so on. A client that branches on the status (retry a 5xx, give up on
a 4xx) cannot learn that from the contract. The application's own error
catalog already knows each code's status and body; this module turns the
codes a route can raise into the route's ``responses=``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .http_errors import (
    ApplicationErrorHttpSpec,
    render_application_error_detail,
    render_application_error_message,
)

# The canonical body, as render_application_error_detail writes it.
_PARAM_VALUE_SCHEMA: dict[str, Any] = {
    "anyOf": [
        {"type": "string"},
        {"type": "integer"},
        {"type": "number"},
        {"type": "boolean"},
        {"type": "null"},
    ]
}
_MESSAGE_DETAIL_SCHEMA: dict[str, Any] = {"type": "string"}
# A custom renderer can write anything; the codes are still listed.
_CUSTOM_DETAIL_SCHEMA: dict[str, Any] = {}
_VALIDATION_STATUS = 422


def _canonical_detail_schema(codes: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["code", "message"],
        "properties": {
            "code": {"type": "string", "enum": codes},
            "message": {"type": "string"},
            "params": {"type": "object", "additionalProperties": _PARAM_VALUE_SCHEMA},
        },
        "additionalProperties": False,
    }


def _detail_schema(specs: list[tuple[str, ApplicationErrorHttpSpec]]) -> dict[str, Any]:
    renderers = {spec.detail_renderer for _code, spec in specs}
    if renderers - {render_application_error_detail, render_application_error_message}:
        return dict(_CUSTOM_DETAIL_SCHEMA)
    schemas: list[dict[str, Any]] = []
    if render_application_error_detail in renderers:
        canonical = sorted(
            code for code, spec in specs if spec.detail_renderer is render_application_error_detail
        )
        schemas.append(_canonical_detail_schema(canonical))
    if render_application_error_message in renderers:
        schemas.append(dict(_MESSAGE_DETAIL_SCHEMA))
    return schemas[0] if len(schemas) == 1 else {"anyOf": schemas}


def application_error_responses(
    catalog: Mapping[str, ApplicationErrorHttpSpec],
    *codes: str,
) -> dict[int | str, dict[str, Any]]:
    """The ``responses=`` entries for a route that can raise ``codes``.

    Each status gets one entry that lists its codes in the description and
    describes the body the catalog renders: the canonical
    ``{"detail": {"code", "message", "params"}}`` with the codes as an enum,
    the legacy ``{"detail": "<message>"}``, or, for a custom renderer, an
    object whose ``detail`` is not described further.

    A code the catalog maps to 422 is left out: FastAPI documents 422 as its
    request-validation error on every route with parameters, and an entry
    here would replace that schema. A code missing from the catalog raises
    ``ValueError``, as it would answer 500 at runtime.
    """

    by_status: dict[int, list[tuple[str, ApplicationErrorHttpSpec]]] = {}
    for code in dict.fromkeys(codes):
        spec = catalog.get(code)
        if spec is None:
            raise ValueError(f"{code!r} is not in the application error catalog")
        if spec.status_code == _VALIDATION_STATUS:
            continue
        by_status.setdefault(spec.status_code, []).append((code, spec))

    responses: dict[int | str, dict[str, Any]] = {}
    for status, specs in sorted(by_status.items()):
        listed = ", ".join(sorted(code for code, _spec in specs))
        responses[status] = {
            "description": f"Application error: {listed}",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["detail"],
                        "properties": {"detail": _detail_schema(specs)},
                    }
                }
            },
        }
    return responses


__all__ = ["application_error_responses"]
