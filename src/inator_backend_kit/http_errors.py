"""FastAPI adapters for transport-neutral application failures."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
import logging
from types import MappingProxyType
from typing import Any, TypeAlias

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import DBAPIError
from starlette.responses import JSONResponse, Response

from .database_errors import _sqlstate, is_database_busy
from .errors import ApplicationError, ErrorKind, ServiceError, _validate_error_code
from .pagination import CURSOR_ERROR_MESSAGE, CursorError


LOGGER = logging.getLogger(__name__)


ErrorDetailRenderer: TypeAlias = Callable[[ApplicationError], Any]
ErrorHeadersRenderer: TypeAlias = Callable[[ApplicationError], Mapping[str, str] | None]
ApplicationErrorHandler: TypeAlias = Callable[
    [Request, ApplicationError], Awaitable[Response]
]
ServiceErrorHandler: TypeAlias = Callable[[Request, Any], Awaitable[Response]]
DatabaseBusyHandler: TypeAlias = Callable[[Request, DBAPIError], Awaitable[Response]]

DATABASE_BUSY_CODE = "database_busy"
DATABASE_BUSY_MESSAGE = "The database is busy; retry after the Retry-After delay"
DEFAULT_DATABASE_BUSY_RETRY_AFTER_SECONDS = 5


DEFAULT_HTTP_STATUS_BY_ERROR_KIND: Mapping[ErrorKind, int] = MappingProxyType(
    {
        ErrorKind.INVALID_INPUT: 400,
        ErrorKind.NOT_FOUND: 404,
        ErrorKind.CONFLICT: 409,
        ErrorKind.FORBIDDEN: 403,
        ErrorKind.UNAVAILABLE: 503,
        ErrorKind.INSUFFICIENT_STORAGE: 507,
        ErrorKind.INTERNAL: 500,
    }
)


def render_application_error_detail(error: ApplicationError) -> dict[str, Any]:
    """Render the canonical problem object nested below FastAPI ``detail``."""

    detail: dict[str, Any] = {
        "code": error.code,
        "message": error.message,
    }
    if error.params:
        detail["params"] = dict(error.params)
    return detail


def render_application_error_message(error: ApplicationError) -> str:
    """Render a legacy string detail while an endpoint is being migrated."""

    return error.message


def no_error_headers(_error: ApplicationError) -> None:
    """Default header renderer for application failures."""

    return None


@dataclass(frozen=True, slots=True)
class ApplicationErrorHttpSpec:
    """Explicit public transport contract for one application error code."""

    kind: ErrorKind
    status_code: int
    detail_renderer: ErrorDetailRenderer = render_application_error_detail
    headers_renderer: ErrorHeadersRenderer = no_error_headers

    def __post_init__(self) -> None:
        if not isinstance(self.kind, ErrorKind):
            raise TypeError("Application error HTTP kind must be an ErrorKind")
        if isinstance(self.status_code, bool) or not 400 <= self.status_code <= 599:
            raise ValueError(
                "Application error HTTP status must be between 400 and 599"
            )
        if not callable(self.detail_renderer):
            raise TypeError("detail_renderer must be callable")
        if not callable(self.headers_renderer):
            raise TypeError("headers_renderer must be callable")


def application_error_http_spec(
    kind: ErrorKind,
    *,
    status_code: int | None = None,
    detail_renderer: ErrorDetailRenderer = render_application_error_detail,
    headers_renderer: ErrorHeadersRenderer = no_error_headers,
) -> ApplicationErrorHttpSpec:
    """Build a catalog entry from a semantic kind with optional overrides."""

    return ApplicationErrorHttpSpec(
        kind=kind,
        status_code=(
            DEFAULT_HTTP_STATUS_BY_ERROR_KIND[kind]
            if status_code is None
            else status_code
        ),
        detail_renderer=detail_renderer,
        headers_renderer=headers_renderer,
    )


def _catalog_copy(
    catalog: Mapping[str, ApplicationErrorHttpSpec],
) -> dict[str, ApplicationErrorHttpSpec]:
    if not isinstance(catalog, Mapping):
        raise TypeError("Application error catalog must be a mapping")
    copied: dict[str, ApplicationErrorHttpSpec] = {}
    for code, spec in catalog.items():
        _validate_error_code(code)
        if not isinstance(spec, ApplicationErrorHttpSpec):
            raise TypeError(
                "Application error catalog values must be ApplicationErrorHttpSpec"
            )
        copied[code] = spec
    return copied


async def _render_http_exception(
    request: Request,
    *,
    status_code: int,
    detail: Any,
    headers: Mapping[str, str] | None = None,
) -> Response:
    return await http_exception_handler(
        request,
        HTTPException(
            status_code=status_code,
            detail=jsonable_encoder(detail),
            headers=dict(headers) if headers is not None else None,
        ),
    )


def make_application_error_handler(
    *,
    catalog: Mapping[str, ApplicationErrorHttpSpec],
    unknown_detail: Any = "Internal server error",
) -> ApplicationErrorHandler:
    """Create a fail-closed handler for one explicit application catalog.

    A code absent from the catalog, a naked/internal ``ApplicationError``, or
    a broken renderer returns the generic 500 response.  The original message
    and params are never reflected on those paths.
    """

    resolved_catalog = _catalog_copy(catalog)

    async def render_unknown_error(request: Request) -> Response:
        try:
            return await _render_http_exception(
                request,
                status_code=500,
                detail=unknown_detail,
            )
        except Exception:
            LOGGER.exception("Failed to render configured internal error response")
            return await _render_http_exception(
                request,
                status_code=500,
                detail="Internal server error",
            )

    async def application_error_handler(
        request: Request,
        error: ApplicationError,
    ) -> Response:
        spec = resolved_catalog.get(error.code)
        if (
            spec is None
            or error.kind is ErrorKind.INTERNAL
            or error.kind is not spec.kind
        ):
            # The answer is a bare 500 and no traceback is logged for a
            # handled exception: say which code fell through, and why. The
            # message and params stay out, as they stay out of the answer.
            if spec is None:
                reason = "is not in the catalog"
            elif error.kind is ErrorKind.INTERNAL:
                reason = "is an internal error"
            else:
                reason = f"is catalogued as {spec.kind.value}"
            LOGGER.error(
                "Application error code=%r kind=%s %s; answered 500 (%s %s, %s)",
                error.code,
                getattr(error.kind, "value", error.kind),
                reason,
                request.method,
                request.url.path,
                type(error).__name__,
            )
            return await render_unknown_error(request)
        try:
            detail = spec.detail_renderer(error)
            headers = spec.headers_renderer(error)
            if headers is not None:
                headers = dict(headers)
                if any(
                    not isinstance(name, str) or not isinstance(value, str)
                    for name, value in headers.items()
                ):
                    raise TypeError("Application error headers must be strings")
            return await _render_http_exception(
                request,
                status_code=spec.status_code,
                detail=detail,
                headers=headers,
            )
        except Exception:
            LOGGER.exception(
                "Failed to render application error code=%s status=%s",
                error.code,
                spec.status_code,
            )
            return await render_unknown_error(request)

    return application_error_handler


def install_application_error_handler(
    app: FastAPI,
    *,
    catalog: Mapping[str, ApplicationErrorHttpSpec],
    unknown_detail: Any = "Internal server error",
) -> ApplicationErrorHandler:
    """Install and return the configured ``ApplicationError`` handler."""

    handler = make_application_error_handler(
        catalog=catalog,
        unknown_detail=unknown_detail,
    )
    app.add_exception_handler(ApplicationError, handler)
    return handler


def make_service_error_handler(
    error_type: type[Exception] = ServiceError,
) -> ServiceErrorHandler:
    """Create the exact FastAPI renderer for a legacy ServiceError type."""

    if not isinstance(error_type, type) or not issubclass(error_type, Exception):
        raise TypeError("error_type must be an Exception class")

    async def service_error_handler(request: Request, error: Any) -> Response:
        return await _render_http_exception(
            request,
            status_code=error.status_code,
            detail=error.detail,
            headers=error.headers,
        )

    return service_error_handler


def make_database_busy_handler(
    *,
    retry_after_seconds: int = DEFAULT_DATABASE_BUSY_RETRY_AFTER_SECONDS,
) -> DatabaseBusyHandler:
    """Create the handler that answers a statement cut off by a timeout with 503.

    A statement over ``statement_timeout`` raises SQLSTATE 57014, usually a
    write queued behind another transaction's lock; ``lock_timeout`` and
    ``NOWAIT`` raise 55P03; a deadlock's victim 40P01 and a serialization
    failure 40001 (``is_database_busy``). A slow read over the bound
    is answered the same way. Unhandled, that was a bare 500 and a full
    traceback for an expected condition. The handler answers
    ``{"detail": {"code": "database_busy", "message": ...}}`` with
    ``Retry-After: <retry_after_seconds>`` and logs one warning line with the
    SQLSTATE, without the statement or its parameters. Any other ``DBAPIError`` is raised again
    and stays a 500. ``setup_inator_app`` installs it.
    """

    if (
        isinstance(retry_after_seconds, bool)
        or not isinstance(retry_after_seconds, int)
        or retry_after_seconds < 1
    ):
        raise ValueError("retry_after_seconds must be a positive whole number")
    headers = {"Retry-After": str(retry_after_seconds)}

    async def database_busy_handler(request: Request, error: DBAPIError) -> Response:
        if not is_database_busy(error):
            raise error
        LOGGER.warning(
            "Database busy on %s %s (SQLSTATE %s); answered 503",
            request.method,
            request.url.path,
            _sqlstate(error),
        )
        return await _render_http_exception(
            request,
            status_code=503,
            detail={"code": DATABASE_BUSY_CODE, "message": DATABASE_BUSY_MESSAGE},
            headers=headers,
        )

    return database_busy_handler


_VALIDATION_ERROR_FIELDS = ("type", "loc", "msg")


async def request_validation_error_handler(
    request: Request,
    error: RequestValidationError,
) -> Response:
    """Render a request validation 422 without echoing the submitted values.

    FastAPI's default body carries every error's ``input`` and ``ctx``, so a
    rejected password or token comes back in the response, where proxies,
    browser tooling and error trackers keep it. Each error keeps ``type``,
    ``loc`` and ``msg``: the fields ``HTTPValidationError`` requires and the
    ones clients read.
    """

    del request
    detail = [
        {field: item[field] for field in _VALIDATION_ERROR_FIELDS if field in item}
        for item in error.errors()
    ]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detail)})


async def cursor_error_handler(request: Request, error: CursorError) -> Response:
    """Answer a cursor ``CursorCodec.decode`` refused with a 400 problem.

    A client sent a tampered, truncated or foreign cursor, or one from an
    older release; without this handler the ``ValueError`` became a 500.
    The body is ``{"detail": {"code", "message"}}`` with the error's code
    (``invalid_cursor``, ``cursor_sort_mismatch`` and so on); the message
    never echoes the cursor.
    """

    return await _render_http_exception(
        request,
        status_code=400,
        detail={
            "code": error.code,
            "message": CURSOR_ERROR_MESSAGE,
        },
    )


def install_service_error_handler(
    app: FastAPI,
    *,
    error_type: type[Exception] = ServiceError,
) -> ServiceErrorHandler:
    """Install and return the compatibility handler for ``error_type``."""

    handler = make_service_error_handler(error_type)
    app.add_exception_handler(error_type, handler)
    return handler


__all__ = [
    "ApplicationErrorHandler",
    "ApplicationErrorHttpSpec",
    "DATABASE_BUSY_CODE",
    "DATABASE_BUSY_MESSAGE",
    "DEFAULT_DATABASE_BUSY_RETRY_AFTER_SECONDS",
    "DEFAULT_HTTP_STATUS_BY_ERROR_KIND",
    "DatabaseBusyHandler",
    "ErrorDetailRenderer",
    "ErrorHeadersRenderer",
    "ServiceErrorHandler",
    "application_error_http_spec",
    "cursor_error_handler",
    "install_application_error_handler",
    "install_service_error_handler",
    "make_application_error_handler",
    "make_database_busy_handler",
    "make_service_error_handler",
    "no_error_headers",
    "render_application_error_detail",
    "render_application_error_message",
    "request_validation_error_handler",
]
