"""The admin commands and queries over :class:`AdminUnitOfWork`.

:class:`AdminService` is what the routes call; an application may call it
too (a CLI, a job). Each command owns one transaction: it locks what it
changes, writes, builds and validates its answer, then commits, so a
failing answer leaves nothing behind. A refusal is an :class:`AdminError`
and rolls the transaction back. A query reads in a unit of work it leaves
without committing.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .._account_state import hash_reset_code, new_reset_code
from ..ids import InvalidEntityId, entity_id_parser_for_model
from ..kit_settings import InstanceSettings
from .config import (
    AdminConfig,
    AdminSettingsOut,
    AdminSettingsPatch,
    AdminUserOut,
    AdminUserRowOut,
    PasswordResetOut,
    UserDeletionRefused,
)
from .errors import (
    AccountDisabled,
    ApiTokenRevocationUnavailable,
    LastAdmin,
    OwnAccount,
    OwnPasswordReset,
    UserDeletionRefusedError,
    UserDeletionUnavailable,
    UserNotFound,
)
from .rows import admin_user_row, admin_user_rows
from .sql import AdminUnitOfWork

_REQUIRED_USER_FIELDS = (
    "is_admin",
    "disabled_at",
    "password_reset_hash",
    "password_reset_expires_at",
)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def check_admin_user_model(user_model: type) -> None:
    """ValueError unless the user model has ``AdminUserFieldsMixin``."""

    missing = [name for name in _REQUIRED_USER_FIELDS if not hasattr(user_model, name)]
    if missing:
        raise ValueError(
            f"{user_model.__name__} needs AdminUserFieldsMixin for the admin router: "
            f"missing {', '.join(missing)}"
        )


class AdminService:
    """Accounts and instance settings, as the instance admin changes them.

    The caller has established that the actor is an admin; ``actor_id`` is
    their user id, for the rules about one's own account. An account is
    answered as an :class:`AdminUserRowOut`, with what the actor may do to
    it (``rows``, and the application's ``user_row_fn``), built before a
    command commits.
    """

    def __init__(
        self, cfg: AdminConfig, unit_of_work: Callable[[], AdminUnitOfWork]
    ) -> None:
        check_admin_user_model(cfg.user_model)
        self._cfg = cfg
        self._unit_of_work = unit_of_work
        self._parse_user_id = entity_id_parser_for_model(cfg.user_model)

    @classmethod
    def for_session(cls, cfg: AdminConfig, session: AsyncSession) -> AdminService:
        """A service whose commands run in ``session`` (not closed here)."""

        return cls(cfg, lambda: AdminUnitOfWork(session, cfg))

    # Queries

    async def list_users(self, *, actor_id: Any = None) -> list[AdminUserRowOut]:
        async with self._unit_of_work() as uow:
            users = await uow.accounts.users()
            seen = await uow.accounts.last_seen()
            avatars = await uow.accounts.avatars([user.id for user in users])
            return admin_user_rows(
                [self._user_out(user, seen, avatars) for user in users],
                actor_id=actor_id,
                deletes=self._cfg.delete_user_fn is not None,
                user_row_fn=self._cfg.user_row_fn,
            )

    async def read_settings(self) -> AdminSettingsOut:
        async with self._unit_of_work() as uow:
            return self._settings_out(await uow.accounts.settings())

    # Commands

    async def disable_user(self, user_id: str, *, actor_id: Any) -> AdminUserRowOut:
        """Block sign-in, end every session and API token, drop a reset code,
        revoke the unused invites it made, forget its push subscriptions;
        then the application's ``disable_user_fn``, in the same transaction."""

        async with self._unit_of_work() as uow:
            target = await self._target(uow, user_id)
            if str(target.id) == str(actor_id):
                raise OwnAccount("You cannot disable your own account")
            await self._keep_an_admin(uow, target)
            target = await self._target(uow, user_id, for_update=True)
            if target.disabled_at is None:
                target.disabled_at = datetime.now(timezone.utc)
            target.password_reset_hash = None
            target.password_reset_expires_at = None
            await uow.accounts.revoke_sessions(target.id)
            await uow.accounts.delete_tokens(target.id)
            await uow.accounts.delete_push_subscriptions(target.id)
            await uow.accounts.revoke_invites(target.id)
            if self._cfg.disable_user_fn is not None:
                await self._cfg.disable_user_fn(target, uow.session)
            response = await self._reloaded_row(uow, target, actor_id)
            await uow.commit()
            return response

    async def enable_user(self, user_id: str, *, actor_id: Any = None) -> AdminUserRowOut:
        async with self._unit_of_work() as uow:
            target = await self._target(uow, user_id, for_update=True)
            target.disabled_at = None
            response = await self._reloaded_row(uow, target, actor_id)
            await uow.commit()
            return response

    async def issue_password_reset(
        self, user_id: str, *, actor_id: Any = None, revoke_api_tokens: bool = False
    ) -> PasswordResetOut:
        """A one-time code, answered once; the row keeps only its SHA-256.

        With ``actor_id`` (the routes always pass it) an admin gets no code
        for their own account (409 ``own_password_reset``): they change
        their password under Account, so they cannot lock themselves out
        with a code that goes astray. Issuing changes nothing else: the
        current password and sessions last until the code is used. With
        ``revoke_api_tokens`` that use also deletes the account's API
        tokens: not before, or a session still open could make new ones.
        """

        if revoke_api_tokens and self._cfg.token_model is None:
            raise ApiTokenRevocationUnavailable()
        async with self._unit_of_work() as uow:
            target = await self._target(uow, user_id, for_update=True)
            if actor_id is not None and str(target.id) == str(actor_id):
                raise OwnPasswordReset()
            if target.disabled_at is not None:
                raise AccountDisabled()
            code = new_reset_code(revoke_api_tokens=revoke_api_tokens)
            expires_at = datetime.now(timezone.utc) + self._cfg.password_reset_ttl
            # One live code per account: a new one replaces the last.
            target.password_reset_hash = hash_reset_code(code)
            target.password_reset_expires_at = expires_at
            response = PasswordResetOut(code=code, expires=expires_at.isoformat())
            await uow.commit()
            return response

    async def update_user(
        self, user_id: str, *, is_admin: bool, actor_id: Any = None
    ) -> AdminUserRowOut:
        """Make an account an admin or take the role.

        With ``actor_id`` (the routes always pass it) an admin cannot take
        their own role (409 ``own_account``): another admin does. The last
        enabled admin keeps it whoever asks (409 ``last_admin``). Taking
        the role while only admins may invite revokes the unused invites the
        account made.
        """

        async with self._unit_of_work() as uow:
            target = await self._target(uow, user_id)
            if not is_admin and actor_id is not None and str(target.id) == str(actor_id):
                raise OwnAccount("You cannot remove your own admin role; another admin can")
            if not is_admin:
                await self._keep_an_admin(uow, target)
            target = await self._target(uow, user_id, for_update=True)
            if target.is_admin and not is_admin:
                # An invite made as an admin is not one a member may make.
                settings = await uow.accounts.settings()
                if settings.invite_creators == "admins":
                    await uow.accounts.revoke_invites(target.id)
            target.is_admin = is_admin
            response = await self._reloaded_row(uow, target, actor_id)
            await uow.commit()
            return response

    async def delete_user(self, user_id: str, *, actor_id: Any) -> None:
        """Delete through the application's ``delete_user_fn``, then the
        account with its sessions and tokens, in one transaction."""

        delete_user_fn = self._cfg.delete_user_fn
        if delete_user_fn is None:
            raise UserDeletionUnavailable()
        async with self._unit_of_work() as uow:
            target = await self._target(uow, user_id)
            if str(target.id) == str(actor_id):
                raise OwnAccount("You cannot delete your own account")
            await self._keep_an_admin(uow, target)
            target = await self._target(uow, user_id, for_update=True)
            try:
                await delete_user_fn(target, uow.session)
            except UserDeletionRefused as refusal:
                # Leaving the unit of work with the error rolls back
                # whatever the hook had changed.
                raise UserDeletionRefusedError(refusal.reason) from None
            await uow.accounts.delete_user(target)
            await uow.commit()

    async def update_settings(self, changes: AdminSettingsPatch) -> AdminSettingsOut:
        values = changes.model_dump(exclude_none=True)
        async with self._unit_of_work() as uow:
            await uow.accounts.write_settings(**values)
            response = self._settings_out(await uow.accounts.settings())
            await uow.commit()
            return response

    # Rules

    async def _target(
        self, uow: AdminUnitOfWork, user_id: str, *, for_update: bool = False
    ) -> Any:
        try:
            parsed = self._parse_user_id(user_id)
        except (InvalidEntityId, ValueError, TypeError):
            raise UserNotFound() from None
        user = await uow.accounts.user(parsed, for_update=for_update)
        if user is None:
            raise UserNotFound()
        return user

    async def _keep_an_admin(self, uow: AdminUnitOfWork, target: Any) -> None:
        """Refuse unless an enabled admin other than ``target`` remains.

        Locks every enabled admin row first: a concurrent demotion waits
        there and then counts what this one left.
        """

        admins = await uow.accounts.lock_enabled_admins()
        if not target.is_admin or target.disabled_at is not None:
            return
        if not [admin for admin in admins if admin != target.id]:
            raise LastAdmin()

    # Answers

    async def _reloaded_row(
        self, uow: AdminUnitOfWork, user: Any, actor_id: Any
    ) -> AdminUserRowOut:
        """The changed account's row, before the commit: a hook that fails rolls it back."""

        await uow.accounts.reload(user)
        out = self._user_out(user, await uow.accounts.last_seen(), await uow.accounts.avatars([user.id]))
        # The admins as this command leaves them (its own change flushed),
        # read without a lock: it only words the row (see enabled_admins).
        admins = await uow.accounts.enabled_admins()
        return admin_user_row(
            out,
            actor_id=actor_id,
            deletes=self._cfg.delete_user_fn is not None,
            last_admin=admins == [user.id],
            user_row_fn=self._cfg.user_row_fn,
        )

    @staticmethod
    def _user_out(user: Any, seen: dict[Any, datetime], avatars: dict[Any, str]) -> AdminUserOut:
        return AdminUserOut(
            id=str(user.id),
            username=user.username,
            created=_iso(getattr(user, "created_at", None)),
            last_seen=_iso(seen.get(user.id)),
            is_admin=bool(user.is_admin),
            disabled=user.disabled_at is not None,
            avatar=avatars.get(user.id),
        )

    def _settings_out(self, settings: InstanceSettings) -> AdminSettingsOut:
        return AdminSettingsOut(
            registration_mode=settings.registration_mode,
            invite_creators=settings.invite_creators,
        )
