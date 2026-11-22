"""Whether a password may sign an account in: per instance and per account.

Two switches, both off by default (password login works as before):

- ``auth.password_login`` in the application's ``KitSettingMixin`` table:
  ``"disabled"`` turns password sign-in off for the whole instance (an admin
  does this at ``/admin/sso`` once single sign-on works for them).
- ``password_login_disabled`` on the user (``PasswordLoginFieldsMixin``): the
  account's owner turned their own password off at ``/auth/password-login``.

``PASSWORD_LOGIN_BREAK_GLASS=1`` in the environment lets admins sign in with a
password whatever both switches say: the way back in when the identity
provider is down. Every such sign-in is logged.

An account made by single sign-on has no password: its ``password_hash`` is
``NO_PASSWORD`` (empty), which no password matches.

``/auth/login``, ``/auth/register`` and ``/auth/password-reset`` consult the
``PasswordLoginPolicy`` given as ``AuthConfig.password_login_policy``; the
single sign-on routes (``inator_backend_kit.oidc``) consult it for the
lockout guard.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Boolean, false
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

PASSWORD_LOGIN_KEY = "auth.password_login"
PASSWORD_LOGIN_VALUES = ("enabled", "disabled")
PASSWORD_LOGIN_DISABLED = "password_login_disabled"
BREAK_GLASS_ENV = "PASSWORD_LOGIN_BREAK_GLASS"
NO_PASSWORD = ""

logger = logging.getLogger(__name__)


class PasswordLoginFieldsMixin:
    """The user's own "no password sign-in" switch (next to an auth mixin)."""

    password_login_disabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


def has_password(user: Any) -> bool:
    """Whether the account has a password at all (one made by SSO has none)."""

    return bool(getattr(user, "password_hash", NO_PASSWORD))


@dataclass(frozen=True)
class PasswordLoginFacts:
    """What the policy needs of a user, copied before its session is rolled back."""

    is_admin: bool
    password_login_disabled: bool


def break_glass_from_env() -> bool:
    return os.environ.get(BREAK_GLASS_ENV, "").strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class PasswordLoginPolicy:
    """The two switches and the admins' break-glass, read on each request."""

    setting_model: type | None
    break_glass: bool = False

    @classmethod
    def from_env(cls, setting_model: type | None) -> "PasswordLoginPolicy":
        policy = cls(setting_model=setting_model, break_glass=break_glass_from_env())
        if policy.break_glass:
            logger.warning(
                "%s is set: admins may sign in with a password even where "
                "password sign-in is switched off",
                BREAK_GLASS_ENV,
            )
        return policy

    async def instance_enabled(self, db: AsyncSession) -> bool:
        """``auth.password_login`` is not ``"disabled"`` (no row: enabled)."""

        if self.setting_model is None:
            return True
        row = await db.get(self.setting_model, PASSWORD_LOGIN_KEY)
        return not (row is not None and row.value == "disabled")

    @staticmethod
    def facts(user: Any) -> PasswordLoginFacts:
        return PasswordLoginFacts(
            is_admin=bool(getattr(user, "is_admin", False)),
            password_login_disabled=bool(
                getattr(user, "password_login_disabled", False)
            ),
        )

    def nobody_may(self, instance_enabled: bool) -> bool:
        """True when no password can sign anyone in (checked before bcrypt)."""

        return not instance_enabled and not self.break_glass

    def allows(self, instance_enabled: bool, facts: PasswordLoginFacts) -> bool:
        """Whether this account may sign in with its (already verified) password."""

        if instance_enabled and not facts.password_login_disabled:
            return True
        if self.break_glass and facts.is_admin:
            logger.warning("Admin password sign-in through %s", BREAK_GLASS_ENV)
            return True
        return False


async def write_password_login(
    db: AsyncSession, setting_model: type, enabled: bool
) -> None:
    """Store ``auth.password_login`` (no commit)."""

    value = "enabled" if enabled else "disabled"
    row = await db.get(setting_model, PASSWORD_LOGIN_KEY)
    if row is None:
        db.add(setting_model(key=PASSWORD_LOGIN_KEY, value=value))
    else:
        row.value = value
