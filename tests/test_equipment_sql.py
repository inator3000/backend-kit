"""The reference equipment table and repository, on SQLite.

Secrets live in their own column, encrypted when the application says so;
a repository sees only its scope's rows; a read leaves no transaction open
for the device I/O that follows it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.equipment import (
    EquipmentContent,
    EquipmentRecordMixin,
    SQLAlchemyEquipmentRepository,
)
from inator_backend_kit.ids import uuid7
from inator_backend_kit.secret_columns import EncryptedText
from inator_backend_kit.secret_storage import Keyring, SecretStorageFormat
from inator_backend_kit.testing import sqlite_test_engine

KEYRING = Keyring.generate(SecretStorageFormat("equipment-test:enc:v1:"))
API_KEY = "s3cr3t-api-key-0451"


class Base(DeclarativeBase):
    pass


class Equipment(Base, EquipmentRecordMixin):
    __tablename__ = "equipment"
    __equipment_secrets_type__ = EncryptedText("equipment.secrets", keyring=lambda: KEYRING)

    workspace_id: Mapped[str] = mapped_column(sa.String(36), nullable=False)


class PlainEquipment(Base, EquipmentRecordMixin):
    __tablename__ = "plain_equipment"


def content(name: str = "Eletta", **secrets: str) -> EquipmentContent:
    return EquipmentContent(
        provider_id="delonghi.ecam",
        name=name,
        notes=None,
        config={"host": "coffee.local", "port": 6053},
        secrets=secrets,
    )


@pytest_asyncio.fixture
async def sessions(tmp_path: Path):
    engine = sqlite_test_engine(tmp_path / "equipment.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield engine, async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.mark.asyncio
async def test_a_record_round_trips_with_its_secret_encrypted_at_rest(sessions) -> None:
    engine, make_session = sessions
    async with make_session() as session:
        repository = SQLAlchemyEquipmentRepository(session, Equipment, scope={"workspace_id": "w1"})
        added = await repository.add_equipment(content(api_key=API_KEY))
        assert not session.in_transaction()

    async with make_session() as session:
        repository = SQLAlchemyEquipmentRepository(session, Equipment, scope={"workspace_id": "w1"})
        read = await repository.get_equipment(added.id)
        assert not session.in_transaction()

    assert read is not None
    assert read.secrets == {"api_key": API_KEY}
    assert read.config == {"host": "coffee.local", "port": 6053}
    assert read.created_at is not None
    async with engine.connect() as connection:
        raw = (await connection.execute(sa.text("SELECT config, secrets FROM equipment"))).one()
    assert API_KEY not in raw.config
    assert API_KEY not in raw.secrets and raw.secrets.startswith("equipment-test:enc:v1:")


@pytest.mark.asyncio
async def test_a_repository_sees_and_changes_only_its_scope(sessions) -> None:
    _, make_session = sessions
    async with make_session() as session:
        mine = SQLAlchemyEquipmentRepository(session, Equipment, scope={"workspace_id": "w1"})
        theirs = SQLAlchemyEquipmentRepository(session, Equipment, scope={"workspace_id": "w2"})
        own = await mine.add_equipment(content("Mine"))
        other = await theirs.add_equipment(content("Theirs", api_key=API_KEY))

        assert [record.name for record in await mine.list_equipment()] == ["Mine"]
        assert await mine.get_equipment(other.id) is None
        assert await mine.replace_equipment(other.id, content("Taken")) is None
        assert await mine.delete_equipment(other.id) is False
        assert (await theirs.get_equipment(other.id)).name == "Theirs"

        replaced = await mine.replace_equipment(own.id, content("Renamed", api_key="new"))
        assert replaced.name == "Renamed" and replaced.secrets == {"api_key": "new"}
        cleared = await mine.replace_equipment(own.id, content("Renamed"))
        assert cleared.secrets == {}
        assert await mine.delete_equipment(own.id) is True
        assert await mine.list_equipment() == []
        assert await mine.get_equipment(uuid7()) is None


@pytest.mark.asyncio
async def test_without_an_encrypted_type_the_secrets_column_is_plain_text(sessions) -> None:
    engine, make_session = sessions
    async with make_session() as session:
        repository = SQLAlchemyEquipmentRepository(session, PlainEquipment)
        added = await repository.add_equipment(content(api_key=API_KEY))
        assert (await repository.get_equipment(added.id)).secrets == {"api_key": API_KEY}
    async with engine.connect() as connection:
        raw = (await connection.execute(sa.text("SELECT secrets FROM plain_equipment"))).scalar()
    assert raw == '{"api_key":"s3cr3t-api-key-0451"}'


def test_a_scope_must_name_a_column() -> None:
    with pytest.raises(ValueError, match="no scope column"):
        SQLAlchemyEquipmentRepository(None, PlainEquipment, scope={"workspace_id": "w1"})  # type: ignore[arg-type]
