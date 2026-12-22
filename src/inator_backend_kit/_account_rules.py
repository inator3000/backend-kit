"""What every way of making an account or giving it a new password shares.

``POST /auth/register``, ``POST /auth/password-reset`` and the operator
command (:mod:`inator_backend_kit.accounts`) all go through
:class:`AccountRules`. That gives one set of username and password rules and
one way an account is inserted: the bootstrap claim, the application's
registration hook and the preferences seed. It also gives one way a new
password ends the account's sessions. Refusals are the routes' coded
``HTTPException`` (``detail.code``), which the command turns into its own exit
statuses.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ._account_state import (
    delete_user_api_tokens,
    delete_user_push_subscriptions,
    revoke_user_sessions,
)
from ._auth_models import (
    BCRYPT_PASSWORD_MAX_BYTES,
    PASSWORD_MIN_LENGTH,
    USERNAME_MAX_LENGTH,
    USERNAME_MIN_LENGTH,
    _meets_password_policy,
    _registration_username,
)
from .bootstrap import Bootstrap
from .kit_settings import stage_bootstrap_claim
from .password_login import PASSWORD_LOGIN_DISABLED, PasswordLoginPolicy
from .preferences import SQLPreferences

# Stable ``detail.code`` values; ``auth`` re-exports them.
PASSWORD_POLICY_VIOLATION = "password_policy_violation"
USERNAME_TAKEN = "username_taken"
USERNAME_INVALID = "username_invalid"
BOOTSTRAP_ALREADY_CLAIMED = "bootstrap_already_claimed"


def _coded_http_error(
    status_code: int,
    code: str,
    message: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> HTTPException:
    """An HTTPException with the kit's canonical ``{code, message, params}``."""

    detail: dict[str, Any] = {"code": code, "message": message}
    if params:
        detail["params"] = params
    return HTTPException(status_code, detail, headers=headers)


def _password_policy_violation(subject: str) -> HTTPException:
    return _coded_http_error(
        422,
        PASSWORD_POLICY_VIOLATION,
        f"{subject} must be at least {PASSWORD_MIN_LENGTH} "
        f"characters and at most {BCRYPT_PASSWORD_MAX_BYTES} UTF-8 bytes",
        params={
            "min_length": PASSWORD_MIN_LENGTH,
            "max_bytes": BCRYPT_PASSWORD_MAX_BYTES,
        },
    )


def _password_login_disabled() -> HTTPException:
    return _coded_http_error(
        403,
        PASSWORD_LOGIN_DISABLED,
        "Password sign-in is switched off; use single sign-on",
    )


def username_matches(user_model: type, username: str) -> Any:
    """The condition registration and sign-in find a username by."""

    return func.lower(func.trim(user_model.username)) == username


@dataclass(frozen=True)
class AccountRules:
    """The parts of an application's auth wiring an account is made with.

    ``token_model`` is the application's API-token model. A new password
    deletes the account's tokens where the application says it always does
    (``revoke_tokens``, from ``token_revoked_on_password_change``) or whoever
    sets it asks for that.
    """

    user_model: type
    setting_model: type | None = None
    bootstrap: Bootstrap | None = None
    after_register_fn: Callable[[Any, Any], Awaitable[Any]] | None = None
    preferences_model: type | None = None
    password_login_policy: PasswordLoginPolicy | None = None
    session_model: type | None = None
    token_model: type | None = None
    revoke_tokens: bool = False
    push_subscription_model: type | None = None

    def username(self, value: str) -> str:
        """The username registration stores, or 422 ``username_invalid``."""

        username = _registration_username(value)
        if username is None:
            raise _coded_http_error(
                422,
                USERNAME_INVALID,
                f"Username must contain between {USERNAME_MIN_LENGTH} and "
                f"{USERNAME_MAX_LENGTH} letters, numbers, dots, underscores or "
                "hyphens, and start and end with a letter or number",
                params={
                    "min_length": USERNAME_MIN_LENGTH,
                    "max_length": USERNAME_MAX_LENGTH,
                },
            )
        return username

    def check_password(self, password: str, subject: str = "The password") -> None:
        """422 ``password_policy_violation`` for a password registration refuses."""

        if not _meets_password_policy(password):
            raise _password_policy_violation(subject)

    async def check_password_login(self, db: AsyncSession) -> None:
        """403 where password sign-in is off: such an account could not sign in."""

        if self.password_login_policy is None:
            return
        enabled = await self.password_login_policy.instance_enabled(db)
        await db.rollback()
        if not enabled:
            raise _password_login_disabled()

    async def insert(
        self,
        db: AsyncSession,
        *,
        username: str,
        password_hash: str,
        admin: bool = False,
        claims_bootstrap: bool = False,
        fields: Mapping[str, Any] | None = None,
        locale: str | None = None,
        time_zone: str | None = None,
    ) -> Any:
        """Add the account to the caller's transaction (no commit).

        A taken username rolls back and raises 400 ``username_taken``. With
        ``claims_bootstrap`` the account claims the instance, which another
        first account may have done meanwhile: 409
        ``bootstrap_already_claimed``. Then the application's registration
        hook runs, and the preferences take the sign-up's locale and zone.
        """

        users = self.user_model
        existing = (
            await db.execute(
                select(users).where(username_matches(users, username)).limit(1)
            )
        ).scalar_one_or_none()
        if existing:
            await db.rollback()
            raise _coded_http_error(400, USERNAME_TAKEN, "Username already taken")
        values: dict[str, Any] = {"username": username, "password_hash": password_hash}
        if admin or claims_bootstrap:
            values["is_admin"] = True
        values.update(fields or {})
        user = users(**values)
        db.add(user)
        await db.flush()
        if claims_bootstrap:
            stage_bootstrap_claim(db, self.setting_model, user.id)
            try:
                await db.flush()
            except IntegrityError:
                # Another first account claimed the instance while this one
                # hashed its password; it is the admin.
                await db.rollback()
                raise _coded_http_error(
                    409,
                    BOOTSTRAP_ALREADY_CLAIMED,
                    "This instance was just set up by another account: "
                    "ask its admin for an invite",
                ) from None
        if self.after_register_fn is not None:
            await self.after_register_fn(user, db)
        if self.preferences_model is not None:
            await SQLPreferences(db, self.preferences_model).seed_detected(
                user.id, locale=locale, time_zone=time_zone
            )
        return user

    async def end_access_after_new_password(
        self, db: AsyncSession, user_id: Any, *, revoke_api_tokens: bool = False
    ) -> None:
        """What a password set without the old one ends (no commit).

        Every browser session and the push subscriptions, since a reset is
        how a taken-over account is recovered; and the API tokens, with
        ``revoke_api_tokens`` or where the application says a new password
        always ends them.
        """

        await revoke_user_sessions(db, self.session_model, user_id)
        if revoke_api_tokens or self.revoke_tokens:
            await delete_user_api_tokens(db, self.token_model, user_id)
        await delete_user_push_subscriptions(db, self.push_subscription_model, user_id)
