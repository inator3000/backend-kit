from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy import Integer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.persistence_core import (
    flush_unique_or_error,
    owned_row_or_error,
)


class Base(DeclarativeBase):
    pass


class OwnedRecord(Base):
    __tablename__ = "pure_owned_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)


class DomainNotFound(Exception):
    pass


class DomainConflict(Exception):
    pass


class ScalarResult:
    def __init__(self, row: object | None) -> None:
        self._row = row

    def scalar_one_or_none(self) -> object | None:
        return self._row


class Session:
    def __init__(self, *, row: object | None = None, error: Exception | None = None) -> None:
        self.row = row
        self.error = error
        self.executed = None
        self.rollbacks = 0

    async def execute(self, statement):
        self.executed = statement
        return ScalarResult(self.row)

    async def flush(self) -> None:
        if self.error is not None:
            raise self.error

    async def rollback(self) -> None:
        self.rollbacks += 1


def duplicate_error() -> IntegrityError:
    return IntegrityError(
        "INSERT",
        {},
        sqlite3.IntegrityError("UNIQUE constraint failed: records.name"),
    )


def foreign_key_error() -> IntegrityError:
    return IntegrityError(
        "INSERT",
        {},
        sqlite3.IntegrityError("FOREIGN KEY constraint failed"),
    )


@pytest.mark.asyncio
async def test_owned_row_uses_domain_error_without_leaking_invalid_ids() -> None:
    session = Session(row=OwnedRecord(id=7, user_id=11))
    row = await owned_row_or_error(
        session,  # type: ignore[arg-type]
        OwnedRecord,
        "7",
        11,
        error_factory=DomainNotFound,
    )
    assert row.id == 7
    with pytest.raises(DomainNotFound, match="OwnedRecord not found"):
        await owned_row_or_error(
            Session(),  # type: ignore[arg-type]
            OwnedRecord,
            "not-an-int",
            11,
            error_factory=DomainNotFound,
        )


@pytest.mark.asyncio
async def test_flush_unique_translates_only_duplicates() -> None:
    duplicate = Session(error=duplicate_error())
    with pytest.raises(DomainConflict, match="duplicate"):
        await flush_unique_or_error(
            duplicate,  # type: ignore[arg-type]
            error_factory=DomainConflict,
            detail="duplicate",
            rollback=True,
        )
    assert duplicate.rollbacks == 1

    foreign_key = Session(error=foreign_key_error())
    with pytest.raises(IntegrityError):
        await flush_unique_or_error(
            foreign_key,  # type: ignore[arg-type]
            error_factory=DomainConflict,
            detail="duplicate",
        )
