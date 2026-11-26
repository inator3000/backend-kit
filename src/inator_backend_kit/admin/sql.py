"""The admin feature's SQL: the accounts it reads and changes, and its unit
of work.

Nothing here commits or rolls back; :class:`AdminUnitOfWork` does, for the
command that entered it.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..audit import INCLUDE_ALL_WORKSPACES_OPTION
from .._account_state import (
    delete_user_api_tokens,
    delete_user_push_subscriptions,
    revoke_unused_invites,
    revoke_user_sessions,
)
from ..kit_settings import (
    InstanceSettings,
    read_instance_settings,
    write_instance_settings,
)
from ..uow import SQLAlchemyUnitOfWork
from .config import AdminConfig


class SQLAdminAccounts:
    """Accounts, their credentials and the instance settings, in one session."""

    def __init__(self, session: AsyncSession, cfg: AdminConfig) -> None:
        self._db = session
        self._user = cfg.user_model
        self._setting = cfg.setting_model
        self._session = cfg.session_model
        self._token = cfg.token_model
        self._push = cfg.push_subscription_model
        self._invite = cfg.invite_model
        self._avatar = cfg.avatar_model
        self._avatar_prefix = cfg.avatar_prefix

    async def avatars(self, user_ids: Iterable[Any]) -> dict[Any, str]:
        """Each of ``user_ids``' avatar URL that has one; none without ``avatar_model``."""

        if self._avatar is None:
            return {}
        # Imported here: ``avatars`` needs the ``photos`` extra (Pillow), which
        # an application without ``avatar_model`` does not install.
        from ..avatars import avatar_urls

        return await avatar_urls(self._db, self._avatar, user_ids, prefix=self._avatar_prefix)

    async def users(self) -> Sequence[Any]:
        U = self._user
        return (
            (await self._db.execute(select(U).order_by(U.created_at, U.id)))
            .scalars()
            .all()
        )

    async def user(self, user_id: Any, *, for_update: bool = False) -> Any | None:
        U = self._user
        query = select(U).where(U.id == user_id)
        if for_update:
            query = query.with_for_update()
        return (await self._db.execute(query)).scalar_one_or_none()

    async def lock_enabled_admins(self) -> list[Any]:
        """The ids of every enabled admin, their rows locked in id order.

        A concurrent demotion waits here, then counts what this one left.
        """

        U = self._user
        return list(
            (
                await self._db.execute(
                    select(U.id)
                    .where(U.is_admin.is_(True), U.disabled_at.is_(None))
                    .order_by(U.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )

    async def enabled_admins(self) -> list[Any]:
        """The ids of every enabled admin, in id order, read without a lock.

        For an answer, not a rule: a command that keeps an admin locks
        them first (:meth:`lock_enabled_admins`), so its own read is exact;
        locking them here, after the command's target, would take the
        locks in the other order and deadlock against it.
        """

        U = self._user
        return list(
            (
                await self._db.execute(
                    select(U.id)
                    .where(U.is_admin.is_(True), U.disabled_at.is_(None))
                    .order_by(U.id)
                )
            )
            .scalars()
            .all()
        )

    async def last_seen(self) -> dict[Any, datetime]:
        """Per user, the latest browser-session activity or API-token use."""

        seen: dict[Any, datetime] = {}

        def note(rows: Any) -> None:
            for user_id, when in rows:
                if when is None:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                if user_id not in seen or when > seen[user_id]:
                    seen[user_id] = when

        Session, Token = self._session, self._token
        if Session is not None:
            note(
                await self._db.execute(
                    select(Session.user_id, func.max(Session.updated_at)).group_by(
                        Session.user_id
                    )
                )
            )
        if Token is not None and hasattr(Token, "last_used_at"):
            # An account's tokens in every workspace: a workspace-owned token
            # model under the statement scope is read across all of them.
            note(
                await self._db.execute(
                    select(Token.user_id, func.max(Token.last_used_at))
                    .group_by(Token.user_id)
                    .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
                )
            )
        return seen

    async def revoke_sessions(self, user_id: Any) -> None:
        await revoke_user_sessions(self._db, self._session, user_id)

    async def delete_tokens(self, user_id: Any) -> None:
        await delete_user_api_tokens(self._db, self._token, user_id)

    async def revoke_invites(self, user_id: Any) -> None:
        await revoke_unused_invites(self._db, self._invite, user_id)

    async def delete_push_subscriptions(self, user_id: Any) -> None:
        await delete_user_push_subscriptions(self._db, self._push, user_id)

    async def delete_user(self, user: Any) -> None:
        """The user row with its browser sessions and API tokens."""

        if self._session is not None:
            await self._db.execute(
                delete(self._session).where(self._session.user_id == user.id)
            )
        await delete_user_api_tokens(self._db, self._token, user.id)
        await self._db.delete(user)
        await self._db.flush()

    async def reload(self, user: Any) -> None:
        """Flush the changes and re-read the row for the response."""

        await self._db.flush()
        await self._db.refresh(user)

    async def settings(self) -> InstanceSettings:
        return await read_instance_settings(self._db, self._setting)

    async def write_settings(self, **values: str) -> None:
        await write_instance_settings(self._db, self._setting, **values)
        await self._db.flush()


class AdminUnitOfWork(SQLAlchemyUnitOfWork):
    """One admin command's transaction; ``accounts`` reads and writes in it."""

    def __init__(self, session: AsyncSession, cfg: AdminConfig) -> None:
        super().__init__(session)
        self.accounts = SQLAdminAccounts(session, cfg)
