"""What the acting admin may do to each account row.

The admin routes answer every account as an :class:`AdminUserRowOut`: the
account and, for each action, whether the admin may take it and, where not,
why (``reasons``). The flags say the kit's own refusals ahead of the
request, so a page offers only what the server allows:

- one's own account cannot be disabled, deleted or lose its admin role
  (another admin does it; 409 ``own_account``);
- the instance's last enabled admin cannot be disabled, deleted or lose the
  role (409 ``last_admin``);
- without ``delete_user_fn`` no account is deleted
  (409 ``user_deletion_unavailable``);
- a disabled account gets no reset code until it is enabled again.

The application's ``user_row_fn`` (``AdminConfig``, ``create_auth_bundle``'s
``admin_user_row_fn``) then has its own word on each row.

The acting admin is an enabled admin, so the last enabled admin is only ever
their own account: a row answered after a command needs no count of the
admins (``last_admin`` stays false), and the list counts them from its rows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .config import AdminUserOut, AdminUserReasonsOut, AdminUserRowOut

OWN_ACCOUNT_REASON = "That’s you: another admin can do this"
LAST_ADMIN_REASON = "The instance’s last admin: make another account an admin first"
NO_DELETION_REASON = "This application doesn’t delete accounts: disable it instead"
DISABLED_REASON = "Enable the account first"

UserRowFn = Callable[[AdminUserRowOut, str], AdminUserRowOut]


def _first(*reasons: str | None) -> str | None:
    return next((reason for reason in reasons if reason), None)


def admin_user_row(
    user: AdminUserOut,
    *,
    actor_id: Any,
    deletes: bool,
    last_admin: bool = False,
    user_row_fn: UserRowFn | None = None,
) -> AdminUserRowOut:
    """``user`` with what the admin ``actor_id``, an enabled admin, may do to it.

    ``deletes``: the application deletes accounts (``delete_user_fn``).
    ``last_admin``: ``user`` is the instance's only enabled admin.
    """

    actor_id = str(actor_id)
    own = OWN_ACCOUNT_REASON if user.id == actor_id else None
    last = LAST_ADMIN_REASON if last_admin and user.is_admin and not user.disabled else None
    reasons = AdminUserReasonsOut(
        disable=_first(own, last),
        delete=_first(None if deletes else NO_DELETION_REASON, own, last),
        change_admin=_first(own, last),
        reset_password=DISABLED_REASON if user.disabled else None,
    )
    row = AdminUserRowOut(
        **user.model_dump(),
        can_disable=reasons.disable is None,
        can_delete=reasons.delete is None,
        can_change_admin=reasons.change_admin is None,
        can_reset_password=reasons.reset_password is None,
        reasons=reasons,
    )
    return user_row_fn(row, actor_id) if user_row_fn is not None else row


def admin_user_rows(
    users: Iterable[AdminUserOut],
    *,
    actor_id: Any,
    deletes: bool,
    user_row_fn: UserRowFn | None = None,
) -> list[AdminUserRowOut]:
    """Every account in ``users`` as a row for the admin ``actor_id``."""

    users = list(users)
    admins = [user for user in users if user.is_admin and not user.disabled]
    return [
        admin_user_row(
            user,
            actor_id=actor_id,
            deletes=deletes,
            last_admin=len(admins) == 1,
            user_row_fn=user_row_fn,
        )
        for user in users
    ]


__all__ = [
    "DISABLED_REASON",
    "LAST_ADMIN_REASON",
    "NO_DELETION_REASON",
    "OWN_ACCOUNT_REASON",
    "admin_user_row",
    "admin_user_rows",
]
