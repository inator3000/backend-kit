"""Equipment updates on PostgreSQL: two updates of one device at once.
Skipped without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit.equipment import (
    ConfigField,
    EquipmentRecord,
    EquipmentRecordMixin,
    EquipmentService,
    EquipmentStateHub,
    ProviderManifest,
    ProviderRegistry,
    SQLAlchemyEquipmentUnitOfWork,
)

pytest_plugins = ["inator_backend_kit.testing"]

API_KEY = "s3cr3t-api-key-0451"
NEW_KEY = "rotated-key-9876"


class Base(DeclarativeBase):
    pass


class Equipment(Base, EquipmentRecordMixin):
    __tablename__ = "equipment"


class Coffee:
    manifest = ProviderManifest(
        id="delonghi.ecam",
        label="DeLonghi ECAM (ESPHome)",
        fields=(
            ConfigField("host", "Address", required=True),
            ConfigField("api_key", "API encryption key", secret=True, required=True),
        ),
    )


REGISTRY = ProviderRegistry([Coffee()])


@pytest_asyncio.fixture
async def engine(postgres_database: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(make_url(postgres_database).set(drivername="postgresql+asyncpg"))
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()


class PausedAfterRead:
    """A repository that stops after reading the device, until released."""

    def __init__(self, inner: Any, read: asyncio.Event, release: asyncio.Event) -> None:
        self.inner, self.read, self.release = inner, read, release

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    async def get_equipment(self, equipment_id: UUID, *, for_update: bool = False) -> Any:
        record = await self.inner.get_equipment(equipment_id, for_update=for_update)
        self.read.set()
        await self.release.wait()
        return record


def service(session: Any, *, pause: tuple[asyncio.Event, asyncio.Event] | None = None) -> EquipmentService:
    def unit_of_work() -> SQLAlchemyEquipmentUnitOfWork:
        uow = SQLAlchemyEquipmentUnitOfWork(session, Equipment)
        if pause is not None:
            uow.equipment = PausedAfterRead(uow.equipment, *pause)  # type: ignore[assignment]
        return uow

    return EquipmentService(registry=REGISTRY, unit_of_work=unit_of_work, state=EquipmentStateHub())


@pytest.mark.asyncio
async def test_a_rename_during_a_key_rotation_does_not_undo_it(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as setup:
        created = await service(setup).create(
            provider_id="delonghi.ecam",
            name="Eletta",
            notes=None,
            config={"host": "coffee.local", "api_key": API_KEY},
        )
    equipment_id = UUID(str(created["id"]))

    read, release = asyncio.Event(), asyncio.Event()
    async with sessions() as renaming, sessions() as rotating:
        # A member without secret rights renames; the key is left blank.
        rename = asyncio.create_task(
            service(renaming, pause=(read, release)).update(
                equipment_id,
                name="Kitchen",
                notes=None,
                config={"host": "coffee.local"},
                may_change_secrets=False,
            )
        )
        await asyncio.wait_for(read.wait(), timeout=5)
        # Meanwhile the owner rotates the key.
        rotate = asyncio.create_task(
            service(rotating).update(
                equipment_id,
                name="Eletta",
                notes=None,
                config={"host": "coffee.local", "api_key": NEW_KEY},
            )
        )
        await asyncio.sleep(0.3)
        release.set()
        await asyncio.wait_for(asyncio.gather(rename, rotate), timeout=10)

    async with sessions() as check:
        async with SQLAlchemyEquipmentUnitOfWork(check, Equipment) as uow:
            stored: EquipmentRecord | None = await uow.equipment.get_equipment(equipment_id)
    assert stored is not None
    assert stored.secrets == {"api_key": NEW_KEY}, "the rotation was not written over"
