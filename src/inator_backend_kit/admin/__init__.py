"""The instance admin's API: accounts and instance settings.

``create_admin_router(AdminConfig)`` (mounted under ``/api`` by
``setup_inator_app`` when the auth bundle has one) exposes, to admins only
(everyone else gets 403, ``admin_required``):

  GET    /admin/users                      — every account
  POST   /admin/users/{id}/disable         — sign out everywhere, end tokens, block sign-in
  POST   /admin/users/{id}/enable
  POST   /admin/users/{id}/password-reset  — a one-time reset code, answered once
  PATCH  /admin/users/{id}                 — ``{"is_admin": bool}``
  DELETE /admin/users/{id}                 — only through ``delete_user_fn``
  GET    /admin/settings                   — registration and invite settings
  PATCH  /admin/settings

The routes are transport (``http``) over :class:`AdminService` (``service``),
whose commands own their transaction through :class:`AdminUnitOfWork`
(``sql``); an application may call the service itself. Refusals are
:class:`AdminError` (``errors``), rendered by the handler
``setup_inator_app`` installs with the router.

The user model needs ``AdminUserFieldsMixin``; the settings live in the
``KitSettingMixin`` table (see ``kit_settings``).

Provisional, kit-first: written for Thinginator, its first application,
whose browser half is ``@inator/ui-kit`` 1.58.0. It may change in a minor
release until Thinginator runs on it.

The instance keeps at least one admin who can sign in: revoking, disabling
or deleting the last enabled admin answers 409 ``last_admin``. The admin
rows are locked first, so two admins demoting each other at once leave one.
An admin cannot disable or delete their own account, nor take their own
admin role (409 ``own_account``): another admin does. Nor do they get a
reset code for their own account (409 ``own_password_reset``): they change
their password under Account, so a lost code cannot lock them out.

Every account the routes answer (the list, disable, enable, the role) is an
:class:`AdminUserRowOut`: with ``can_disable``, ``can_delete``,
``can_change_admin``, ``can_reset_password`` and, for each one off, its
reason, so the page offers only what the server allows (``rows``). The
application adds its own with ``AdminConfig.user_row_fn``
(``create_auth_bundle(admin_user_row_fn=...)``).

A reset code is never logged or stored: the user row keeps its SHA-256 and
the response carries the code once, for the admin to hand over. The user
sets a new password with it at ``POST /auth/password-reset``; that ends
their browser sessions, and their API tokens when the admin asked for that
with the code (``{"revoke_api_tokens": true}``) or the application always does
(``token_revoked_on_password_change``).

Disabling an account ends what the kit knows of it. What else speaks for it,
such as the workspace invites it made, the application ends in the same
transaction with ``AdminConfig.disable_user_fn``
(``create_auth_bundle(disable_user_fn=...)``).

Deleting an account is an application decision. Without ``delete_user_fn``
the route answers 409 ``user_deletion_unavailable``. The hook receives the
user and the session inside the deleting transaction, deletes or reassigns
the application's data and may raise :class:`UserDeletionRefused` with a
reason the admin sees (409 ``user_deletion_refused``); the kit then deletes
the user's sessions, tokens and the user row.
"""

from __future__ import annotations

from .config import (
    DEFAULT_PASSWORD_RESET_TTL,
    AdminConfig,
    AdminSettingsOut,
    AdminSettingsPatch,
    AdminUserOut,
    AdminUserPatch,
    AdminUserReasonsOut,
    AdminUserRowOut,
    PasswordResetIn,
    PasswordResetOut,
    UserDeletionRefused,
)
from .errors import (
    ADMIN_ERROR_CATALOG,
    ADMIN_REQUIRED,
    API_TOKEN_REVOCATION_UNAVAILABLE,
    LAST_ADMIN,
    OWN_ACCOUNT,
    OWN_PASSWORD_RESET,
    SETTING_INVALID,
    USER_DELETION_REFUSED,
    USER_DELETION_UNAVAILABLE,
    USER_NOT_FOUND,
    AdminError,
    install_admin_error_handler,
)
from .http import create_admin_router
from .rows import (
    DISABLED_REASON,
    LAST_ADMIN_REASON,
    NO_DELETION_REASON,
    OWN_ACCOUNT_REASON,
    OWN_PASSWORD_RESET_REASON,
    admin_user_row,
    admin_user_rows,
)
from .service import AdminService
from .sql import AdminUnitOfWork, SQLAdminAccounts

__all__ = [
    "ADMIN_ERROR_CATALOG",
    "ADMIN_REQUIRED",
    "AdminConfig",
    "AdminError",
    "AdminService",
    "AdminSettingsOut",
    "AdminSettingsPatch",
    "AdminUnitOfWork",
    "AdminUserOut",
    "AdminUserPatch",
    "AdminUserReasonsOut",
    "AdminUserRowOut",
    "API_TOKEN_REVOCATION_UNAVAILABLE",
    "DEFAULT_PASSWORD_RESET_TTL",
    "DISABLED_REASON",
    "LAST_ADMIN",
    "LAST_ADMIN_REASON",
    "NO_DELETION_REASON",
    "OWN_ACCOUNT",
    "OWN_ACCOUNT_REASON",
    "OWN_PASSWORD_RESET",
    "OWN_PASSWORD_RESET_REASON",
    "PasswordResetIn",
    "PasswordResetOut",
    "SETTING_INVALID",
    "SQLAdminAccounts",
    "USER_DELETION_REFUSED",
    "USER_DELETION_UNAVAILABLE",
    "USER_NOT_FOUND",
    "UserDeletionRefused",
    "admin_user_row",
    "admin_user_rows",
    "create_admin_router",
    "install_admin_error_handler",
]
