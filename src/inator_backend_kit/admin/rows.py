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
- an admin gets no reset code for their own account: they change their
  password under Account (409 ``own_password_reset``), so a code that goes
  astray cannot lock them out;
- a disabled account gets no reset code until it is enabled again.

The application's ``user_row_fn`` (``AdminConfig``, ``create_auth_bundle``'s
``admin_user_row_fn``) then has its own word on each row: the ``reasons``
it returns word the kit's refusals and add its own. A refusal of the kit's
stays one (a reason the hook clears is the kit's again), and every
``can_<x>`` is ``reasons.<x> is None``, whatever the hook set: the row
never offers what the server refuses, nor an action whose reason it says.

:class:`AdminService` builds the rows inside its unit of work, before a
command commits, so a hook that fails, or answers what is no row, rolls the
command back.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from .config import AdminUserOut, AdminUserReasonsOut, AdminUserRowOut

_ACTIONS = ("disable", "delete", "change_admin", "reset_password")

OWN_ACCOUNT_REASON = "That’s you: another admin can do this"
OWN_PASSWORD_RESET_REASON = "Your own password: change it under Account → Change password"
LAST_ADMIN_REASON = "The instance’s last admin: make another account an admin first"
NO_DELETION_REASON = "This application doesn’t delete accounts: disable it instead"
DISABLED_REASON = "Enable the account first"

UserRowFn = Callable[[AdminUserRowOut, str], AdminUserRowOut]


def _first(*reasons: str | None) -> str | None:
    return next((reason for reason in reasons if reason), None)


def _row(user: AdminUserOut, reasons: AdminUserReasonsOut) -> AdminUserRowOut:
    return AdminUserRowOut(
        **user.model_dump(include=set(AdminUserOut.model_fields)),
        **{f"can_{action}": getattr(reasons, action) is None for action in _ACTIONS},
        reasons=reasons,
    )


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
        reset_password=_first(
            OWN_PASSWORD_RESET_REASON if own else None,
            DISABLED_REASON if user.disabled else None,
        ),
    )
    row = _row(user, reasons)
    if user_row_fn is None:
        return row
    answered = user_row_fn(row, actor_id)
    if not isinstance(answered, AdminUserRowOut):
        raise TypeError(f"user_row_fn answered {type(answered).__name__}, not an AdminUserRowOut")
    # Only its reasons count, validated (model_copy does not): a reason it
    # clears where the kit refused is the kit's again; the flags follow.
    worded = AdminUserReasonsOut.model_validate(answered.reasons.model_dump())
    merged = AdminUserReasonsOut(
        **{action: _first(getattr(worded, action), getattr(reasons, action)) for action in _ACTIONS}
    )
    return _row(user, merged)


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
    "OWN_PASSWORD_RESET_REASON",
    "admin_user_row",
    "admin_user_rows",
]
