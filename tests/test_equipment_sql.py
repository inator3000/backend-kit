"""The reference equipment table and repository, on SQLite.

Secrets live in their own column, encrypted when the application says so;
a repository sees only its scope's rows and leaves the commit to the unit
of work that holds it.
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
    equipment_unit_of_work_factory,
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
        uow = equipment_unit_of_work_factory(session, Equipment, scope={"workspace_id": "w1"})()
        async with uow:
            added = await uow.equipment.add_equipment(content(api_key=API_KEY))
            await uow.commit()

    async with make_session() as session:
        uow = equipment_unit_of_work_factory(session, Equipment, scope={"workspace_id": "w1"})()
        async with uow:
            read = await uow.equipment.get_equipment(added.id)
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
        async with equipment_unit_of_work_factory(session, PlainEquipment)() as uow:
            added = await uow.equipment.add_equipment(content(api_key=API_KEY))
            assert (await uow.equipment.get_equipment(added.id)).secrets == {"api_key": API_KEY}
            await uow.commit()
    async with engine.connect() as connection:
        raw = (await connection.execute(sa.text("SELECT secrets FROM plain_equipment"))).scalar()
    assert raw == '{"api_key":"s3cr3t-api-key-0451"}'


@pytest.mark.asyncio
async def test_a_write_is_the_unit_of_works_to_commit_with_the_rest_of_it(sessions) -> None:
    # The repository shares the caller's session: committing there would
    # also commit whatever else the command has pending, before it is done.
    engine, make_session = sessions
    async with make_session() as session:
        uow = equipment_unit_of_work_factory(session, Equipment, scope={"workspace_id": "w1"})()
        async with uow:
            session.add(PlainEquipment(provider_id="manual", name="Unrelated"))
            added = await uow.equipment.add_equipment(content(api_key=API_KEY))
            assert added.created_at is not None, "server-set columns are read back"
            await uow.rollback()
        uow = equipment_unit_of_work_factory(session, Equipment, scope={"workspace_id": "w1"})()
        async with uow:
            assert await uow.equipment.list_equipment() == []

    async with engine.connect() as connection:
        assert (await connection.execute(sa.text("SELECT count(*) FROM equipment"))).scalar() == 0
        assert (await connection.execute(sa.text("SELECT count(*) FROM plain_equipment"))).scalar() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["replace", "delete"])
async def test_a_change_left_uncommitted_is_rolled_back(sessions, write: str) -> None:
    _, make_session = sessions
    async with make_session() as session:
        factory = equipment_unit_of_work_factory(session, Equipment, scope={"workspace_id": "w1"})
        async with factory() as uow:
            added = await uow.equipment.add_equipment(content(api_key=API_KEY))
            await uow.commit()
        async with factory() as uow:
            if write == "replace":
                await uow.equipment.replace_equipment(added.id, content("Renamed", api_key="new"))
            else:
                assert await uow.equipment.delete_equipment(added.id) is True
        async with factory() as uow:
            kept = await uow.equipment.get_equipment(added.id)

    assert kept is not None and kept.name == "Eletta" and kept.secrets == {"api_key": API_KEY}


def test_a_scope_must_name_a_column() -> None:
    with pytest.raises(ValueError, match="no scope column"):
        SQLAlchemyEquipmentRepository(None, PlainEquipment, scope={"workspace_id": "w1"})  # type: ignore[arg-type]
