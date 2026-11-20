"""The equipment routes' application errors and their HTTP catalog.

Every refusal is an :class:`EquipmentError`. The routes of
``create_equipment_router`` render them with :data:`EQUIPMENT_ERROR_CATALOG`
themselves (:class:`EquipmentErrorRoute`), whatever catalog the application
installs for its own errors, so the equipment API needs no entry in it.
Merging the catalog into the application's is harmless and still works.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine, Mapping
from types import MappingProxyType
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from ..errors import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    ForbiddenError,
    InvalidInputError,
    NotFoundError,
)
from ..http_errors import (
    ApplicationErrorHttpSpec,
    application_error_http_spec,
    make_application_error_handler,
    render_application_error_detail,
)

EQUIPMENT_NOT_FOUND = "equipment.not_found"
EQUIPMENT_PROVIDER_UNKNOWN = "equipment.provider_unknown"
EQUIPMENT_PROVIDER_UNAVAILABLE = "equipment.provider_unavailable"
EQUIPMENT_CONFIG_INVALID = "equipment.config_invalid"
EQUIPMENT_TEST_UNSUPPORTED = "equipment.test_unsupported"
EQUIPMENT_SECRET_FORBIDDEN = "equipment.secret_forbidden"


class EquipmentError(ApplicationError):
    """Base of the equipment routes' refusals."""


class EquipmentNotFound(EquipmentError, NotFoundError):
    def __init__(self) -> None:
        super().__init__(EQUIPMENT_NOT_FOUND, "No such equipment")


class ProviderUnknown(EquipmentError, InvalidInputError):
    """A request named a provider that is not installed."""

    def __init__(self, provider_id: str) -> None:
        super().__init__(
            EQUIPMENT_PROVIDER_UNKNOWN,
            "No provider is installed under this id",
            params={"provider_id": provider_id},
        )


class ProviderUnavailable(EquipmentError, ConflictError):
    """Stored equipment whose provider is no longer installed."""

    def __init__(self, provider_id: str) -> None:
        super().__init__(
            EQUIPMENT_PROVIDER_UNAVAILABLE,
            "The provider of this equipment is not installed",
            params={"provider_id": provider_id},
        )


class TestUnsupported(EquipmentError, InvalidInputError):
    __test__ = False  # not a pytest class

    def __init__(self, provider_id: str) -> None:
        super().__init__(
            EQUIPMENT_TEST_UNSUPPORTED,
            "This provider cannot test a connection",
            params={"provider_id": provider_id},
        )


class SecretChangeForbidden(EquipmentError, ForbiddenError):
    def __init__(self) -> None:
        super().__init__(
            EQUIPMENT_SECRET_FORBIDDEN,
            "You may not set or remove the stored secrets of equipment",
        )


class EquipmentConfigError(EquipmentError, InvalidInputError):
    """Settings the kit or the provider refused.

    ``fields`` maps a setting's key to what is wrong with it; ``message``
    is the summary, or the whole story when no single field is at fault.
    A provider's ``validate_config`` raises it (a ``ValueError`` or
    ``TypeError`` it raises becomes one without fields).
    """

    def __init__(
        self,
        message: str = "Some settings are not valid",
        *,
        fields: Mapping[str, str] | None = None,
    ) -> None:
        self.fields: Mapping[str, str] = MappingProxyType(dict(fields or {}))
        params = {"field": next(iter(self.fields))} if self.fields else None
        super().__init__(EQUIPMENT_CONFIG_INVALID, message, params=params)


def render_config_error_detail(error: ApplicationError) -> dict[str, Any]:
    """The canonical detail with ``fields``: ``{key: message}``."""

    detail = render_application_error_detail(error)
    detail["fields"] = dict(getattr(error, "fields", {}) or {})
    return detail


EQUIPMENT_ERROR_CATALOG: Mapping[str, ApplicationErrorHttpSpec] = MappingProxyType(
    {
        EQUIPMENT_NOT_FOUND: application_error_http_spec(ErrorKind.NOT_FOUND),
        EQUIPMENT_PROVIDER_UNKNOWN: application_error_http_spec(ErrorKind.INVALID_INPUT),
        EQUIPMENT_PROVIDER_UNAVAILABLE: application_error_http_spec(ErrorKind.CONFLICT),
        EQUIPMENT_CONFIG_INVALID: application_error_http_spec(
            ErrorKind.INVALID_INPUT, detail_renderer=render_config_error_detail
        ),
        EQUIPMENT_TEST_UNSUPPORTED: application_error_http_spec(ErrorKind.INVALID_INPUT),
        EQUIPMENT_SECRET_FORBIDDEN: application_error_http_spec(ErrorKind.FORBIDDEN),
    }
)
"""Every code the equipment routes raise; the routes render it themselves."""

_render_equipment_error = make_application_error_handler(catalog=EQUIPMENT_ERROR_CATALOG)


class EquipmentErrorRoute(APIRoute):
    """A route that answers an :class:`EquipmentError` from its catalog.

    A router cannot install an exception handler on the application that
    mounts it, and an application that did not merge the catalog answered
    every refusal (unknown id, unknown provider, refused settings) 500.
    ``include_router`` keeps the route class, so the refusals render
    wherever the router is mounted.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except EquipmentError as error:
                return await _render_equipment_error(request, error)

        return handle


__all__ = [
    "EQUIPMENT_CONFIG_INVALID",
    "EQUIPMENT_ERROR_CATALOG",
    "EQUIPMENT_NOT_FOUND",
    "EQUIPMENT_PROVIDER_UNAVAILABLE",
    "EQUIPMENT_PROVIDER_UNKNOWN",
    "EQUIPMENT_SECRET_FORBIDDEN",
    "EQUIPMENT_TEST_UNSUPPORTED",
    "EquipmentConfigError",
    "EquipmentError",
    "EquipmentErrorRoute",
    "EquipmentNotFound",
    "ProviderUnavailable",
    "ProviderUnknown",
    "SecretChangeForbidden",
    "TestUnsupported",
    "render_config_error_detail",
]
