"""What an application gives the admin feature, and what it answers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal, Optional

from pydantic import StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from ..api_models import StrictResponseModel
from ..validation import StrictRequestModel

DEFAULT_PASSWORD_RESET_TTL = timedelta(hours=24)


class UserDeletionRefused(Exception):
    """Raised by ``delete_user_fn``: this account must not be deleted now."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class AdminConfig:
    """Glue for the admin router and :class:`AdminService`.

    user_model:      the User class, with ``AdminUserFieldsMixin``.
    setting_model:   the ``KitSettingMixin`` class.
    get_db:          FastAPI dependency yielding an AsyncSession.
    get_current_user: the JWT user dependency (API tokens do not administer).
    session_model:   the browser-session class: disabling revokes the
                     sessions, and "last seen" is their latest activity.
    token_model:     the API-token class: disabling deletes the tokens, and
                     their last use counts as seen.
    invite_model:    the invite class (with ``created_by_user_id``):
                     disabling an account revokes the unused invites it
                     made, and so does taking its admin role while only
                     admins may invite (``invite_creators``).
    push_subscription_model:
                     the Web Push subscription class (rows with
                     ``user_id``): disabling forgets the account's
                     subscriptions, so its devices are sent nothing.
    delete_user_fn:  ``async (user, db) -> None``; see the package docs.
    disable_user_fn: ``async (user, db) -> None``: the application's part of
                     disabling an account, such as revoking the workspace
                     invites it made. It runs in the disabling transaction,
                     after the kit has set ``disabled_at`` and ended the
                     sessions, tokens and invites; raising rolls all of it
                     back. Disabling an account that is disabled already
                     runs it again. The user may own rows in several
                     workspaces: a statement on workspace-owned rows needs
                     ``INCLUDE_ALL_WORKSPACES_OPTION`` where the statement
                     scope is on.
    password_reset_ttl: how long a reset code lasts (24 hours).
    user_row_fn:     ``(row, admin_id) -> row``: the application's own word
                     on an account row before it is answered. ``row`` is an
                     :class:`AdminUserRowOut` with the kit's flags (see
                     ``rows``), ``admin_id`` the acting admin's id (a
                     string, as ``row.id``); the hook returns the row with
                     its ``reasons`` worded and what else is off
                     (``row.model_copy(update=...)``). Only the reasons
                     count: a refusal of the kit's stays one, and each
                     ``can_<x>`` follows ``reasons.<x>``. It runs before a
                     command commits; raising rolls the command back.

    ``get_db`` and ``get_current_user`` are the router's; the service reads
    only the models, the hook and the lifetimes.
    """

    user_model: type
    setting_model: type
    get_db: Callable[..., Any]
    get_current_user: Callable[..., Any]
    session_model: type | None = None
    token_model: type | None = None
    invite_model: type | None = None
    push_subscription_model: type | None = None
    delete_user_fn: Optional[Callable[[Any, AsyncSession], Awaitable[None]]] = None
    disable_user_fn: Optional[Callable[[Any, AsyncSession], Awaitable[None]]] = None
    password_reset_ttl: timedelta = DEFAULT_PASSWORD_RESET_TTL
    user_row_fn: Optional[Callable[["AdminUserRowOut", str], "AdminUserRowOut"]] = None
    # The application's avatars table (``inator_backend_kit.avatars``): each
    # row of ``/admin/users`` then carries its account's ``avatar`` URL, under
    # ``avatar_prefix`` (the API prefix the avatar routes are mounted under).
    avatar_model: type | None = None
    avatar_prefix: str = "/api"


class AdminUserOut(StrictResponseModel):
    id: str
    username: str
    created: str | None
    last_seen: str | None
    is_admin: bool
    disabled: bool
    # ``/api/avatars/<user id>/<version>`` with ``AdminConfig.avatar_model``;
    # null without a picture or without the model (the initials stand in).
    avatar: str | None = None


class AdminUserReasonsOut(StrictResponseModel):
    """Why an action is off for the row, by action; null where it is on."""

    disable: str | None = None
    delete: str | None = None
    change_admin: str | None = None
    reset_password: str | None = None


class AdminUserRowOut(AdminUserOut):
    """An account as the admin routes answer it: with what the acting admin
    may do to it, so the page offers only that and says why the rest is off."""

    # Disable, and Enable for a disabled account.
    can_disable: bool
    can_delete: bool
    # Make admin / Remove admin.
    can_change_admin: bool
    can_reset_password: bool
    reasons: AdminUserReasonsOut


class PasswordResetIn(StrictRequestModel):
    """The admin's choice for one reset; the body may be left out."""

    # As in ``POST /auth/password``: also end every API token of the account,
    # when the code is used. Strict: only a JSON boolean decides a deletion.
    revoke_api_tokens: StrictBool = False


class PasswordResetOut(StrictResponseModel):
    """The reset code, shown to the admin once; it is stored only hashed."""

    code: str
    expires: str


class AdminSettingsOut(StrictResponseModel):
    registration_mode: Literal["invite", "open", "closed"]
    invite_creators: Literal["admins", "all"]


class AdminUserPatch(StrictRequestModel):
    is_admin: StrictBool


class AdminSettingsPatch(StrictRequestModel):
    registration_mode: Optional[Literal["invite", "open", "closed"]] = None
    invite_creators: Optional[Literal["admins", "all"]] = None
