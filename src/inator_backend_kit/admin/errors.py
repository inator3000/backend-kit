"""The admin commands' refusals and their HTTP catalog.

Every refusal is an :class:`AdminError`, a semantic error of its kind.
``setup_inator_app`` renders them with :data:`ADMIN_ERROR_CATALOG` when it
mounts the admin router (:func:`install_admin_error_handler`), whatever
catalog the application installs for its own errors, so the admin API needs
no entry in it. The wire shape is the kit's: ``{"detail": {"code",
"message"}}``.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from fastapi import FastAPI

from .._account_state import ACCOUNT_DISABLED
from ..errors import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    InvalidInputError,
    NotFoundError,
)
from ..http_errors import (
    ApplicationErrorHandler,
    ApplicationErrorHttpSpec,
    application_error_http_spec,
    make_application_error_handler,
)

ADMIN_REQUIRED = "admin_required"
LAST_ADMIN = "last_admin"
OWN_ACCOUNT = "own_account"
OWN_PASSWORD_RESET = "own_password_reset"
USER_NOT_FOUND = "user_not_found"
USER_DELETION_UNAVAILABLE = "user_deletion_unavailable"
USER_DELETION_REFUSED = "user_deletion_refused"
SETTING_INVALID = "setting_invalid"
API_TOKEN_REVOCATION_UNAVAILABLE = "api_token_revocation_unavailable"


class AdminError(ApplicationError):
    """Base of the admin commands' refusals."""


class UserNotFound(AdminError, NotFoundError):
    def __init__(self) -> None:
        super().__init__(USER_NOT_FOUND, "No such account")


class LastAdmin(AdminError, ConflictError):
    def __init__(self) -> None:
        super().__init__(
            LAST_ADMIN,
            "This is the instance's last admin; make another account an admin first",
        )


class OwnAccount(AdminError, ConflictError):
    def __init__(self, message: str) -> None:
        super().__init__(OWN_ACCOUNT, message)


class OwnPasswordReset(AdminError, ConflictError):
    """An admin asked for a reset code for their own account.

    Not a permission question: it keeps an admin from locking themselves
    out. The code would end every session of theirs at once and depend on a
    code that may be lost before it is used; their own password changes
    under Account, with the current one.
    """

    def __init__(self) -> None:
        super().__init__(
            OWN_PASSWORD_RESET,
            "Change your own password under Account → Change password; "
            "a reset code is for someone else's account",
        )


class AccountDisabled(AdminError, ConflictError):
    def __init__(self) -> None:
        super().__init__(
            ACCOUNT_DISABLED, "Enable the account before resetting its password"
        )


class UserDeletionUnavailable(AdminError, ConflictError):
    def __init__(self) -> None:
        super().__init__(
            USER_DELETION_UNAVAILABLE,
            "This application does not delete accounts; disable it instead",
        )


class UserDeletionRefusedError(AdminError, ConflictError):
    """The application's ``delete_user_fn`` kept the account; its reason."""

    def __init__(self, reason: str) -> None:
        super().__init__(
            USER_DELETION_REFUSED,
            reason.strip() or "The application keeps this account",
        )


class ApiTokenRevocationUnavailable(AdminError, InvalidInputError):
    """``revoke_api_tokens`` where the router knows no API-token model."""

    def __init__(self) -> None:
        super().__init__(
            API_TOKEN_REVOCATION_UNAVAILABLE,
            "This server cannot revoke API tokens with a password reset",
        )


class SettingInvalid(AdminError, InvalidInputError):
    def __init__(self, message: str) -> None:
        super().__init__(SETTING_INVALID, message)


ADMIN_ERROR_CATALOG: Mapping[str, ApplicationErrorHttpSpec] = MappingProxyType(
    {
        USER_NOT_FOUND: application_error_http_spec(ErrorKind.NOT_FOUND),
        LAST_ADMIN: application_error_http_spec(ErrorKind.CONFLICT),
        OWN_ACCOUNT: application_error_http_spec(ErrorKind.CONFLICT),
        OWN_PASSWORD_RESET: application_error_http_spec(ErrorKind.CONFLICT),
        ACCOUNT_DISABLED: application_error_http_spec(ErrorKind.CONFLICT),
        USER_DELETION_UNAVAILABLE: application_error_http_spec(ErrorKind.CONFLICT),
        USER_DELETION_REFUSED: application_error_http_spec(ErrorKind.CONFLICT),
        API_TOKEN_REVOCATION_UNAVAILABLE: application_error_http_spec(
            ErrorKind.INVALID_INPUT
        ),
        SETTING_INVALID: application_error_http_spec(ErrorKind.INVALID_INPUT),
    }
)


def install_admin_error_handler(app: FastAPI) -> ApplicationErrorHandler:
    """Render :class:`AdminError` with :data:`ADMIN_ERROR_CATALOG`.

    Registered for the subclass, it answers the admin refusals before an
    application's own ``ApplicationError`` handler would.
    """

    handler = make_application_error_handler(catalog=ADMIN_ERROR_CATALOG)
    app.add_exception_handler(AdminError, handler)
    return handler
