"""Whether a password may sign an account in, with single sign-on mounted.

- ``PASSWORD_LOGIN=off`` in the environment switches password sign-in off
  for the whole instance. The lockout guard keeps it on while single sign-on
  is not enabled or no admin has linked their own account at its issuer, so
  the switch cannot shut every admin out; ``/admin/sso`` says which.
- An account's owner may remove their own password once they have linked an
  identity (``POST /auth/password/remove``). Such an account, like one made by
  single sign-on, stores ``NO_PASSWORD`` (empty), which no password matches;
  an admin's reset code gives it a password again.

``PASSWORD_LOGIN_BREAK_GLASS=1`` is for emergencies only (the identity
provider is down while password sign-in is off): it lets admins sign in with
a password whatever ``PASSWORD_LOGIN`` says. Set it, restart, sign in as an
admin, then remove it and restart again. It is off by default and logged at
startup and on each use.

``/auth/login`` and ``/auth/register`` consult the ``PasswordLoginPolicy``
given as ``AuthConfig.password_login_policy``; ``/auth/password-reset`` does
not, as an admin's reset code is how a password-less account gets one.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

PASSWORD_LOGIN_DISABLED = "password_login_disabled"
BREAK_GLASS_ENV = "PASSWORD_LOGIN_BREAK_GLASS"
NO_PASSWORD = ""

logger = logging.getLogger(__name__)


def has_password(user: Any) -> bool:
    """Whether the account has a password at all (one made by SSO has none)."""

    return bool(getattr(user, "password_hash", NO_PASSWORD))


@dataclass(frozen=True)
class PasswordLoginFacts:
    """What the policy needs of a user, copied before its session is rolled back."""

    is_admin: bool


def break_glass_from_env() -> bool:
    return os.environ.get(BREAK_GLASS_ENV, "").strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class PasswordLoginPolicy:
    """The instance switch, its lockout guard and the admins' break-glass.

    switched_on:    ``PASSWORD_LOGIN`` (True unless it says off).
    sso_issuer:     the enabled provider's issuer, None while SSO is off.
    identity_model, user_model:
                    where the guard looks for an admin linked at ``sso_issuer``.
    """

    switched_on: bool = True
    break_glass: bool = False
    sso_issuer: str | None = None
    identity_model: type | None = None
    user_model: type | None = None

    def __post_init__(self) -> None:
        if self.break_glass:
            logger.warning(
                "%s is set: admins may sign in with a password even where "
                "password sign-in is switched off. Remove it once you are back in.",
                BREAK_GLASS_ENV,
            )
        if not self.switched_on and self.sso_issuer is None:
            logger.warning(
                "PASSWORD_LOGIN=off has no effect while single sign-on is not enabled"
            )

    async def lockout_reason(self, db: AsyncSession) -> str | None:
        """Why ``PASSWORD_LOGIN=off`` is not in effect; None when it may be."""

        if self.sso_issuer is None or self.identity_model is None or self.user_model is None:
            return "single sign-on is not enabled"
        Identity, U = self.identity_model, self.user_model
        if not hasattr(U, "is_admin"):
            return "the application has no admins"
        query = (
            select(Identity.id)
            .join(U, U.id == Identity.user_id)
            .where(Identity.issuer == self.sso_issuer, U.is_admin.is_(True))
        )
        if hasattr(U, "disabled_at"):
            query = query.where(U.disabled_at.is_(None))
        if (await db.execute(query.limit(1))).first() is None:
            return "no admin has linked their own account yet (Settings → Account)"
        return None

    async def instance_enabled(self, db: AsyncSession) -> bool:
        """Whether password sign-in is on for the instance (the guard applied)."""

        if self.switched_on:
            return True
        return await self.lockout_reason(db) is not None

    @staticmethod
    def facts(user: Any) -> PasswordLoginFacts:
        return PasswordLoginFacts(is_admin=bool(getattr(user, "is_admin", False)))

    def nobody_may(self, instance_enabled: bool) -> bool:
        """True when no password can sign anyone in (checked before bcrypt)."""

        return not instance_enabled and not self.break_glass

    def allows(self, instance_enabled: bool, facts: PasswordLoginFacts) -> bool:
        """Whether this account may sign in with its (already verified) password."""

        if instance_enabled:
            return True
        if self.break_glass and facts.is_admin:
            logger.warning("Admin password sign-in through %s", BREAK_GLASS_ENV)
            return True
        return False
