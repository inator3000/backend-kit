from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import Integer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.persistence import (
    archive_row,
    commit_or_409,
    ensure_active,
    ensure_archived,
    ensure_unreferenced,
    flush_or_409,
    is_unique_violation,
    owned_row_or_404,
    restore_row,
)


class Base(DeclarativeBase):
    pass


class OwnedRecord(Base):
    __tablename__ = "owned_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer)


class FakeScalarResult:
    def __init__(self, row: object | None) -> None:
        self.row = row

    def scalar_one_or_none(self) -> object | None:
        return self.row


class FakeSession:
    def __init__(
        self,
        *,
        row: object | None = None,
        flush_error: Exception | None = None,
        commit_error: Exception | None = None,
    ) -> None:
        self.row = row
        self.flush_error = flush_error
        self.commit_error = commit_error
        self.executed = None
        self.rollback_calls = 0

    async def execute(self, statement):
        self.executed = statement
        return FakeScalarResult(self.row)

    async def flush(self) -> None:
        if self.flush_error:
            raise self.flush_error

    async def commit(self) -> None:
        if self.commit_error:
            raise self.commit_error

    async def rollback(self) -> None:
        self.rollback_calls += 1


@pytest.mark.asyncio
async def test_owned_row_or_404_filters_id_and_owner_without_leaking() -> None:
    row = OwnedRecord(id=7, user_id=11)
    session = FakeSession(row=row)

    result = await owned_row_or_404(session, OwnedRecord, "7", 11)  # type: ignore[arg-type]

    assert result is row
    compiled = str(session.executed.compile(compile_kwargs={"literal_binds": True}))
    assert "owned_records.id = 7" in compiled
    assert "owned_records.user_id = 11" in compiled

    with pytest.raises(HTTPException) as missing:
        await owned_row_or_404(
            FakeSession(row=None),  # type: ignore[arg-type]
            OwnedRecord,
            7,
            12,
            detail="Record not found",
        )
    assert missing.value.status_code == 404
    assert missing.value.detail == "Record not found"


@pytest.mark.asyncio
async def test_owned_row_invalid_id_is_an_indistinct_404() -> None:
    session = FakeSession(row=object())
    with pytest.raises(HTTPException) as missing:
        await owned_row_or_404(session, OwnedRecord, "uuid-in-an-int-table", 1)  # type: ignore[arg-type]
    assert missing.value.status_code == 404
    assert session.executed is None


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


def test_unique_violation_detection_does_not_mask_other_integrity_errors() -> None:
    assert is_unique_violation(duplicate_error()) is True
    assert is_unique_violation(foreign_key_error()) is False


@pytest.mark.asyncio
async def test_flush_and_commit_translate_only_duplicates_to_409() -> None:
    flush_session = FakeSession(flush_error=duplicate_error())
    with pytest.raises(HTTPException) as duplicate:
        await flush_or_409(flush_session, detail="Name already exists")  # type: ignore[arg-type]
    assert duplicate.value.status_code == 409
    assert duplicate.value.detail == "Name already exists"
    assert flush_session.rollback_calls == 1

    commit_session = FakeSession(commit_error=duplicate_error())
    with pytest.raises(HTTPException):
        await commit_or_409(commit_session)  # type: ignore[arg-type]
    assert commit_session.rollback_calls == 1

    other_session = FakeSession(commit_error=foreign_key_error())
    with pytest.raises(IntegrityError):
        await commit_or_409(other_session)  # type: ignore[arg-type]
    assert other_session.rollback_calls == 1


def test_archive_restore_and_delete_guards() -> None:
    row = SimpleNamespace(deleted_at=None)
    at = datetime(2026, 7, 16, 21, 0, tzinfo=timezone.utc)

    assert ensure_active(row) is row
    assert archive_row(row, at=at) is row
    assert row.deleted_at == at
    assert ensure_archived(row) is row
    with pytest.raises(HTTPException) as already_archived:
        archive_row(row)
    assert already_archived.value.status_code == 409

    assert restore_row(row) is row
    assert row.deleted_at is None
    with pytest.raises(HTTPException) as not_archived:
        restore_row(row)
    assert not_archived.value.status_code == 409

    ensure_unreferenced(0)
    with pytest.raises(HTTPException) as referenced:
        ensure_unreferenced(2, detail="Still in use")
    assert referenced.value.status_code == 409
    assert referenced.value.detail == "Still in use"
    with pytest.raises(ValueError):
        ensure_unreferenced(-1)
    with pytest.raises(ValueError):
        ensure_unreferenced(1.5)  # type: ignore[arg-type]
    with pytest.raises(AttributeError):
        archive_row(SimpleNamespace())
    with pytest.raises(ValueError, match="timezone"):
        archive_row(SimpleNamespace(deleted_at=None), at=datetime(2026, 7, 16))
