"""Transport-neutral application error contracts.

Application and domain code should communicate expected failures through the
semantic subclasses in this module.  HTTP status codes, response bodies and
headers belong to :mod:`inator_backend_kit.http_errors` instead.

``ServiceError`` is a temporary source-compatibility bridge for applications
that already carry HTTP-shaped failures without importing FastAPI.  New code
must use :class:`ApplicationError` subclasses.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar, TypeAlias


ErrorParam: TypeAlias = str | int | float | bool | None
"""A deliberately scalar, JSON-safe public error parameter."""


class ErrorKind(StrEnum):
    """Semantic failure categories understood by transport adapters."""

    INVALID_INPUT = "invalid_input"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    FORBIDDEN = "forbidden"
    UNAVAILABLE = "unavailable"
    INSUFFICIENT_STORAGE = "insufficient_storage"
    INTERNAL = "internal"


_ERROR_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*$")
_ERROR_CODE_MAX_LENGTH = 128


def _validate_error_code(code: str) -> str:
    if not isinstance(code, str):
        raise TypeError("Application error code must be a string")
    if (
        not code
        or len(code) > _ERROR_CODE_MAX_LENGTH
        or _ERROR_CODE_PATTERN.fullmatch(code) is None
    ):
        raise ValueError(
            "Application error code must be a lowercase dotted/dashed identifier "
            f"of at most {_ERROR_CODE_MAX_LENGTH} characters"
        )
    return code


def _copy_error_params(
    params: Mapping[str, ErrorParam] | None,
) -> Mapping[str, ErrorParam]:
    if params is None:
        return MappingProxyType({})
    if not isinstance(params, Mapping):
        raise TypeError("Application error params must be a mapping")

    copied: dict[str, ErrorParam] = {}
    for name, value in params.items():
        if not isinstance(name, str) or not name:
            raise ValueError("Application error param names must be non-empty strings")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(
                "Application error params cannot contain non-finite floats"
            )
        if value is not None and not isinstance(value, str | int | float | bool):
            raise TypeError("Application error params must contain only scalar values")
        copied[name] = value
    return MappingProxyType(copied)


class ApplicationError(Exception):
    """Expected application failure with no transport-specific state.

    The base class intentionally uses ``INTERNAL``.  Raising it directly is
    fail-closed in the HTTP adapter; callers should choose a semantic subclass
    and register its public code in the application's error catalog.
    """

    kind: ClassVar[ErrorKind] = ErrorKind.INTERNAL

    def __init__(
        self,
        code: str,
        message: str,
        *,
        params: Mapping[str, ErrorParam] | None = None,
    ) -> None:
        if not isinstance(message, str):
            raise TypeError("Application error message must be a string")
        if not message or message != message.strip():
            raise ValueError(
                "Application error message must be non-empty and have no "
                "surrounding whitespace"
            )
        self.code = _validate_error_code(code)
        self.message = message
        self.params = _copy_error_params(params)
        super().__init__(message)


class InvalidInputError(ApplicationError):
    """A syntactically valid request violates an application rule."""

    kind = ErrorKind.INVALID_INPUT


class NotFoundError(ApplicationError):
    """The requested application resource is unavailable to the actor."""

    kind = ErrorKind.NOT_FOUND


class ConflictError(ApplicationError):
    """The requested mutation conflicts with current application state."""

    kind = ErrorKind.CONFLICT


class ForbiddenError(ApplicationError):
    """The verified actor is not permitted to perform the operation."""

    kind = ErrorKind.FORBIDDEN


class UnavailableError(ApplicationError):
    """A required dependency or application capability is unavailable."""

    kind = ErrorKind.UNAVAILABLE


class InsufficientStorageError(ApplicationError):
    """A write is refused because the store's free disk space is below reserve.

    Distinct from :class:`UnavailableError`: the application keeps serving
    reads and every other capability; only writes to that store are refused.
    """

    kind = ErrorKind.INSUFFICIENT_STORAGE


class ServiceError(Exception):
    """Deprecated HTTP-shaped compatibility error used during fleet migration.

    Positional construction matches Steam while keyword construction matches
    Money and the other existing applications.  The class remains free of a
    FastAPI import, but its fields are transport-shaped and therefore must not
    be used by new application code.
    """

    def __init__(
        self,
        status_code: int,
        detail: Any,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = dict(headers) if headers is not None else None


__all__ = [
    "ApplicationError",
    "ConflictError",
    "ErrorKind",
    "ErrorParam",
    "ForbiddenError",
    "InsufficientStorageError",
    "InvalidInputError",
    "NotFoundError",
    "ServiceError",
    "UnavailableError",
]
