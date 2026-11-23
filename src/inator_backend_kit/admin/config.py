"""What an application gives the admin feature, and what it answers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Any, Literal, Optional

from pydantic import Field, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from ..api_models import StrictResponseModel
from ..invites import DEFAULT_INVITE_EXPIRES_IN, DEFAULT_INVITE_MAX_EXPIRES_IN
from ..validation import StrictRequestModel, bounded_string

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
    invite_default_expires_in / invite_max_expires_in:
                     deprecated and ignored: an invite lasts INVITE_TTL_DAYS
                     (``inator_backend_kit.invites``).
    invite_has_expiry: False for an invite model without ``expires_at``:
                     the settings then say its invites never expire.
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
    invite_default_expires_in: str = DEFAULT_INVITE_EXPIRES_IN
    invite_max_expires_in: str | None = DEFAULT_INVITE_MAX_EXPIRES_IN
    invite_has_expiry: bool = True
    password_reset_ttl: timedelta = DEFAULT_PASSWORD_RESET_TTL
    user_row_fn: Optional[Callable[["AdminUserRowOut", str], "AdminUserRowOut"]] = None


class AdminUserOut(StrictResponseModel):
    id: str
    username: str
    created: str | None
    last_seen: str | None
    is_admin: bool
    disabled: bool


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


class PasswordResetOut(StrictResponseModel):
    """The reset code, shown to the admin once; it is stored only hashed."""

    code: str
    expires: str


class AdminSettingsOut(StrictResponseModel):
    registration_mode: Literal["invite", "open", "closed"]
    invite_creators: Literal["admins", "all"]
    # Deprecated, kept for older clients: both are INVITE_TTL_DAYS ("7d"),
    # read only ("never" and null where invites cannot expire).
    invite_default_expires_in: str = Field(
        description="Deprecated: the invite lifetime, INVITE_TTL_DAYS, read only.",
        json_schema_extra={"deprecated": True},
    )
    invite_max_expires_in: str | None = Field(
        description="Deprecated: the invite lifetime, INVITE_TTL_DAYS, read only.",
        json_schema_extra={"deprecated": True},
    )


class AdminUserPatch(StrictRequestModel):
    is_admin: StrictBool


class AdminSettingsPatch(StrictRequestModel):
    registration_mode: Optional[Literal["invite", "open", "closed"]] = None
    invite_creators: Optional[Literal["admins", "all"]] = None
    # Deprecated: accepted from an older client and ignored (not stored);
    # the invite lifetime is INVITE_TTL_DAYS.
    invite_default_expires_in: Optional[
        Annotated[str, bounded_string(max_length=16, strip_whitespace=True)]
    ] = None
