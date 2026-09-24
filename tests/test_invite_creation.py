"""POST /invites through the public router, backed by a real SQLite database."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit import (
    InvitesConfig,
    UUIDv7AuthUserMixin,
    UUIDv7InviteCodeMixin,
    create_invites_router,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class InviteCode(UUIDv7InviteCodeMixin, Base):
    __tablename__ = "invite_codes"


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
