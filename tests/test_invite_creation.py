"""POST /invites through the public router, backed by a real SQLite database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import DateTime, String, Uuid, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    InvitesConfig,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    create_invites_router,
    uuid7,
)
from inator_backend_kit.datetimes import as_utc


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class InviteCode(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


class InviteWithoutExpiry(Base):
    """An invite table that predates expiry: revocation works, expiry cannot."""

    __tablename__ = "invites_without_expiry"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid7)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    note: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    used_by_user_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


async def unused_dependency() -> None:
    raise AssertionError("wiring tests never serve a request")


def build_router(invite_model: type = InviteCode, **config: Any) -> None:
    create_invites_router(
        InvitesConfig(
            invite_model=invite_model,
            user_model=User,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
            **config,
        )
    )


def expiry(value: str | None) -> datetime | None:
    """The response's expiry as an aware UTC datetime (SQLite returns naive)."""
    return None if value is None else as_utc(datetime.fromisoformat(value))


@dataclass
class InviteApi:
    client: AsyncClient
    sessions: async_sessionmaker[AsyncSession]
    invite_model: type

    async def add_user(self, username: str, *, is_admin: bool = False) -> UUID:
        async with self.sessions() as db:
            user = User(username=username, password_hash="unused", is_admin=is_admin)
            db.add(user)
            await db.commit()
            return user.id

    async def create(self, user_id: UUID, **body: Any) -> Response:
        return await self.client.post(
            "/invites",
            json=body,
            headers={"X-Test-User": str(user_id)},
        )

    async def assert_lifetime(
        self, user_id: UUID, lifetime: timedelta | None, **body: Any
    ) -> None:
        """Create one invite and check the lifetime it got, as sent and as stored."""
        before = datetime.now(timezone.utc)
        response = await self.create(user_id, **body)
        after = datetime.now(timezone.utc)

        assert response.status_code == 200, response.text
        created = response.json()
        [stored] = [row for row in await self.rows() if row.code == created["code"]]
        stored_expiry = None if stored.expires_at is None else as_utc(stored.expires_at)
        assert expiry(created["expires"]) == stored_expiry
        if lifetime is None:
            assert stored_expiry is None
        else:
            assert stored_expiry is not None
            assert before + lifetime <= stored_expiry <= after + lifetime

    async def rows(self) -> list[Any]:
        async with self.sessions() as db:
            return list((await db.execute(select(self.invite_model))).scalars())


@asynccontextmanager
async def invite_api(
    tmp_path: Path,
    *,
    invite_model: type = InviteCode,
    **config: Any,
) -> AsyncIterator[InviteApi]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'invites.db'}",
        connect_args={"timeout": 20},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def get_db() -> AsyncIterator[AsyncSession]:
        async with sessions() as db:
            yield db

    async def get_current_user(
        x_test_user: str = Header(),
        db: AsyncSession = Depends(get_db),
    ) -> User:
        user = await db.get(User, UUID(x_test_user))
        assert user is not None
        return user

    app = FastAPI()
    app.include_router(
        create_invites_router(
            InvitesConfig(
                invite_model=invite_model,
                user_model=User,
                get_db=get_db,
                get_current_user=get_current_user,
                **config,
            )
        )
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="https://api.test",
        ) as client:
            yield InviteApi(client=client, sessions=sessions, invite_model=invite_model)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expires_in",
    ["9999999999d", "9000y"],
    ids=["beyond-timedelta", "beyond-datetime"],
)
async def test_expiry_too_large_to_represent_is_a_client_error(
    tmp_path: Path,
    expires_in: str,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka, expiresIn=expires_in)

        assert response.status_code == 400
        assert response.json() == {"detail": f"Invalid expires_in: {expires_in}"}
        assert await api.rows() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [{}, {"expiresIn": ""}, {"expiresIn": None}],
    ids=["omitted", "empty", "null"],
)
async def test_invite_without_a_requested_expiry_lasts_seven_days(
    tmp_path: Path,
    body: dict[str, Any],
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=7), **body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("default", "lifetime"),
    [("1d", timedelta(days=1)), ("2y", timedelta(days=730)), ("never", None)],
)
async def test_default_expiry_comes_from_the_config(
    tmp_path: Path,
    default: str,
    lifetime: timedelta | None,
) -> None:
    async with invite_api(tmp_path, default_expires_in=default) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, lifetime)


@pytest.mark.asyncio
@pytest.mark.parametrize(("expires_in", "days"), [("1d", 1), ("30d", 30)])
async def test_requested_expiry_replaces_the_default(
    tmp_path: Path,
    expires_in: str,
    days: int,
) -> None:
    async with invite_api(tmp_path) as api:
        asuka = await api.add_user("asuka")

        await api.assert_lifetime(asuka, timedelta(days=days), expiresIn=expires_in)


@pytest.mark.parametrize("default", ["7x", "7 d", "d", "", None, 7])
def test_wiring_refuses_a_default_that_is_not_a_lifetime(default: object) -> None:
    with pytest.raises(ValueError, match="default_expires_in=.* is not a lifetime"):
        build_router(default_expires_in=default)


def test_wiring_refuses_a_default_expiry_the_model_cannot_store() -> None:
    with pytest.raises(
        ValueError,
        match="needs an expires_at column on InviteWithoutExpiry",
    ):
        build_router(InviteWithoutExpiry)


@pytest.mark.asyncio
async def test_model_without_expires_at_serves_invites_once_expiry_is_off(
    tmp_path: Path,
) -> None:
    async with invite_api(
        tmp_path,
        invite_model=InviteWithoutExpiry,
        default_expires_in="never",
    ) as api:
        asuka = await api.add_user("asuka")

        response = await api.create(asuka)

        assert response.status_code == 200
        assert response.json()["expires"] is None
        assert len(await api.rows()) == 1
