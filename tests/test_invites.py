from __future__ import annotations

from datetime import datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import DateTime, Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.invites import InvitesConfig, create_invites_router


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "invite_test_users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    is_admin: Mapped[bool]


class Invite(Base):
    __tablename__ = "invite_test_invites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String)
    created_by_user_id: Mapped[int] = mapped_column(Integer)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class FakeResult:
    def __init__(self, value=None) -> None:
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class FakeSession:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.statements = []
        self.commit_calls = 0

    async def execute(self, statement):
        self.statements.append(statement)
        return FakeResult(self.results.pop(0))

    async def commit(self) -> None:
        self.commit_calls += 1


async def unused_dependency():
    raise AssertionError("dependency should be passed explicitly")


def delete_endpoint():
    router = create_invites_router(
        InvitesConfig(
            invite_model=Invite,
            user_model=User,
            get_db=unused_dependency,
            get_current_user=unused_dependency,
        )
    )
    return next(
        route.endpoint
        for route in router.routes
        if route.path.endswith("/{code}") and "DELETE" in route.methods
    )


@pytest.mark.asyncio
async def test_revoke_is_an_atomic_compare_and_set() -> None:
    db = FakeSession([7])
    result = await delete_endpoint()(
        "invite",
        user=User(id=3, is_admin=False),
        db=db,
    )

    statement = db.statements[0]
    compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert getattr(statement, "is_update", False)
    assert "invite_test_invites.used_at IS NULL" in compiled
    assert "invite_test_invites.revoked_at IS NULL" in compiled
    assert "invite_test_invites.created_by_user_id = 3" in compiled
    assert result == {"ok": True}
    assert db.commit_calls == 1


@pytest.mark.asyncio
async def test_revoke_reports_redeemed_invite_after_lost_race() -> None:
    row = Invite(
        id=7,
        code="invite",
        created_by_user_id=3,
        used_at=datetime(2026, 7, 17),
        revoked_at=None,
    )
    db = FakeSession([None, row])

    with pytest.raises(HTTPException) as exc_info:
        await delete_endpoint()(
            "invite",
            user=User(id=3, is_admin=False),
            db=db,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Invite already redeemed"
    assert db.commit_calls == 0


async def _revoke_error(row: Invite | None) -> HTTPException:
    db = FakeSession([None, row])
    with pytest.raises(HTTPException) as exc_info:
        await delete_endpoint()(
            "invite",
            user=User(id=3, is_admin=False),
            db=db,
        )
    assert db.commit_calls == 0
    return exc_info.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "used_at", [None, datetime(2026, 7, 17)], ids=["live", "redeemed"]
)
async def test_another_users_invite_looks_like_no_invite(used_at) -> None:
    # A 403 confirmed that a guessed code exists; the answer must be the
    # one a code that never existed gets.
    other = Invite(
        id=8, code="invite", created_by_user_id=4, used_at=used_at, revoked_at=None
    )
    error = await _revoke_error(other)
    missing = await _revoke_error(None)

    assert (error.status_code, error.detail) == (404, "Invite not found")
    assert (error.status_code, error.detail) == (missing.status_code, missing.detail)
