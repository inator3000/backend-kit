"""The single sign-on feature's SQL: accounts and their linked identities, and
its unit of work.

Nothing here commits or rolls back; :class:`OidcUnitOfWork` does, for the
command that entered it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from .._auth_session_values import SIGN_IN_SSO
from ..bootstrap import has_users
from ..uow import SQLAlchemyUnitOfWork


class SQLOidcAccounts:
    """Users and their identities, in one session."""

    def __init__(self, session: AsyncSession, user_model: type, identity_model: type) -> None:
        self._db = session
        self._user = user_model
        self._identity = identity_model

    async def user(self, user_id: Any, *, for_update: bool = False) -> Any | None:
        """The account; ``for_update`` locks its row until the unit of work
        ends, so two changes to its sign-in methods take turns."""

        if not for_update:
            return await self._db.get(self._user, user_id)
        U = self._user
        return (
            await self._db.execute(
                select(U)
                .where(U.id == user_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    async def any_user(self) -> bool:
        return await has_users(self._db, self._user)

    async def identities_of(self, user_id: Any) -> list[Any]:
        I = self._identity  # noqa: E741
        return list(
            (
                await self._db.execute(
                    select(I).where(I.user_id == user_id).order_by(I.created_at, I.id)
                )
            ).scalars()
        )

    async def identity_by_subject(self, issuer: str, subject: str) -> Any | None:
        I = self._identity  # noqa: E741
        return (
            await self._db.execute(select(I).where(I.issuer == issuer, I.subject == subject))
        ).scalar_one_or_none()

    async def add_identity(self, **fields: Any) -> Any:
        identity = self._identity(**fields)
        self._db.add(identity)
        await self._db.flush()
        return identity

    async def delete_identity(self, identity: Any) -> None:
        await self._db.delete(identity)
        await self._db.flush()

    async def email_taken(self, email: str) -> bool:
        """Whether an account has ``email``, in any letter case; True where
        accounts have no email at all."""

        U = self._user
        if not hasattr(U, "email"):
            return True
        query = select(U.id).where(func.lower(U.email) == email.lower())
        return (await self._db.execute(query.limit(1))).first() is not None

    async def another_enabled_admin(self, user_id: Any) -> bool:
        """Whether an enabled admin other than ``user_id`` remains.

        Locks every enabled admin row first, in id order as the admin
        feature does: a concurrent demotion waits here, then counts what
        this one left.
        """

        U = self._user
        query = select(U.id).where(U.is_admin.is_(True))
        if hasattr(U, "disabled_at"):
            query = query.where(U.disabled_at.is_(None))
        admins = (await self._db.execute(query.order_by(U.id).with_for_update())).scalars()
        return any(admin != user_id for admin in admins)

    async def taken_usernames(self, candidates: Sequence[str]) -> set[str]:
        U = self._user
        name = func.lower(func.trim(U.username))
        return set((await self._db.execute(select(name).where(name.in_(list(candidates))))).scalars())

    async def add_user(self, **fields: Any) -> Any:
        user = self._user(**fields)
        self._db.add(user)
        await self._db.flush()
        return user

    async def accounts_without_identity_at(self, issuer: str | None) -> int:
        """Enabled accounts that no identity at ``issuer`` signs in (all of
        them for None: no provider is enabled)."""

        U, I = self._user, self._identity  # noqa: E741
        query = select(func.count()).select_from(U)
        if issuer is not None:
            query = query.where(~exists().where(I.user_id == U.id, I.issuer == issuer))
        if hasattr(U, "disabled_at"):
            query = query.where(U.disabled_at.is_(None))
        return int((await self._db.execute(query)).scalar_one())

    async def end_browser_sessions(
        self, session_model: type, *, user_id: Any | None, sid: str | None
    ) -> int:
        """End the live browser sessions a back-channel logout names; how many.

        With ``sid`` and ``BrowserSessionOidcMixin``: the sessions started in
        that provider session, and with ``user_id`` also its single sign-on
        sessions that recorded no provider session (started before the
        column, or from an ID token without ``sid``), which no ``sid`` could
        otherwise reach. Otherwise, with ``user_id``: every session single
        sign-on started for it (every session of it, without
        ``BrowserSessionSignInMixin``). Nothing else.
        """

        S = session_model
        conditions = [S.revoked_at.is_(None)]
        sso_only = [S.auth_method == SIGN_IN_SSO] if hasattr(S, "auth_method") else []
        if sid is not None and hasattr(S, "oidc_sid"):
            if user_id is None:
                conditions.append(S.oidc_sid == sid)
            else:
                conditions.append(S.user_id == user_id)
                conditions.append(or_(S.oidc_sid == sid, and_(S.oidc_sid.is_(None), *sso_only)))
        elif user_id is not None:
            conditions.append(S.user_id == user_id)
            conditions.extend(sso_only)
        else:
            return 0
        now = datetime.now(timezone.utc)
        ended = await self._db.execute(
            update(S).where(*conditions).values(revoked_at=now, updated_at=now)
        )
        return int(ended.rowcount or 0)

    async def reload(self, row: Any) -> None:
        await self._db.flush()
        await self._db.refresh(row)


class OidcUnitOfWork(SQLAlchemyUnitOfWork):
    """One single sign-on command's transaction; ``accounts`` reads and writes in it."""

    def __init__(self, session: AsyncSession, user_model: type, identity_model: type) -> None:
        super().__init__(session)
        self.accounts = SQLOidcAccounts(session, user_model, identity_model)
