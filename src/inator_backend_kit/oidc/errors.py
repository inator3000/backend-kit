"""The single sign-on commands' refusals and their HTTP catalog.

Every refusal a JSON route answers is an :class:`SsoError`. ``setup_inator_app``
renders them with :data:`SSO_ERROR_CATALOG` when it mounts the single sign-on
routers (:func:`install_sso_error_handler`), so an application's catalog
needs no entry for them. The wire shape is the kit's: ``{"detail": {"code",
"message"}}``. The redirect routes (``start``, ``callback``) answer no JSON:
they send the browser on with ``?sso_error=`` / ``?sso_link=`` codes
(``SIGN_IN_CODES``).
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from fastapi import FastAPI

from ..errors import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    InvalidInputError,
    NotFoundError,
    UnavailableError,
)
from ..http_errors import (
    ApplicationErrorHandler,
    ApplicationErrorHttpSpec,
    application_error_http_spec,
    make_application_error_handler,
)

ADMIN_REQUIRED = "admin_required"
CURRENT_PASSWORD_INVALID = "current_password_invalid"
LAST_SIGN_IN_METHOD = "last_sign_in_method"
SSO_NOT_CONFIGURED = "sso_not_configured"
SSO_ALREADY_LINKED = "sso_already_linked"
SSO_PROVIDER_ERROR = "sso_provider_error"
IDENTITY_NOT_FOUND = "identity_not_found"

# What the redirect routes tell the SPA (``?sso_error=`` on the login page,
# ``?sso_link=`` on the account page).
SIGN_IN_CODES = (
    "state_invalid", "cancelled", "provider_error", "token_invalid", "not_linked",
    "account_disabled", "registration_unavailable", "not_configured", "rate_limited",
    "not_allowed", "groups_missing",
)
LINK_CODES = ("linked", "identity_in_use", "already_linked", *SIGN_IN_CODES)


class SsoError(ApplicationError):
    """Base of the single sign-on commands' refusals."""


class CurrentPasswordInvalid(SsoError, InvalidInputError):
    def __init__(self) -> None:
        super().__init__(CURRENT_PASSWORD_INVALID, "The current password is incorrect")


class LastSignInMethod(SsoError, ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__(LAST_SIGN_IN_METHOD, message)


class SsoNotConfigured(SsoError, NotFoundError):
    def __init__(self) -> None:
        super().__init__(SSO_NOT_CONFIGURED, "Single sign-on is not set up")


class SsoAlreadyLinked(SsoError, ConflictError):
    def __init__(self, label: str) -> None:
        super().__init__(SSO_ALREADY_LINKED, f"Your account is already linked to {label}")


class SsoProviderUnavailable(SsoError, UnavailableError):
    def __init__(self, label: str) -> None:
        super().__init__(SSO_PROVIDER_ERROR, f"{label} could not be reached")


class IdentityNotFound(SsoError, NotFoundError):
    def __init__(self) -> None:
        super().__init__(IDENTITY_NOT_FOUND, "No such linked sign-in")


SSO_ERROR_CATALOG: Mapping[str, ApplicationErrorHttpSpec] = MappingProxyType(
    {
        CURRENT_PASSWORD_INVALID: application_error_http_spec(
            ErrorKind.INVALID_INPUT, status_code=400
        ),
        LAST_SIGN_IN_METHOD: application_error_http_spec(ErrorKind.CONFLICT),
        SSO_NOT_CONFIGURED: application_error_http_spec(ErrorKind.NOT_FOUND),
        SSO_ALREADY_LINKED: application_error_http_spec(ErrorKind.CONFLICT),
        SSO_PROVIDER_ERROR: application_error_http_spec(ErrorKind.UNAVAILABLE, status_code=502),
        IDENTITY_NOT_FOUND: application_error_http_spec(ErrorKind.NOT_FOUND),
    }
)


def install_sso_error_handler(app: FastAPI) -> ApplicationErrorHandler:
    """Render :class:`SsoError` with :data:`SSO_ERROR_CATALOG`.

    Registered for the subclass, it answers the single sign-on refusals before
    an application's own ``ApplicationError`` handler would.
    """

    handler = make_application_error_handler(catalog=SSO_ERROR_CATALOG)
    app.add_exception_handler(SsoError, handler)
    return handler
