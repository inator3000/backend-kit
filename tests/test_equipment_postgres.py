"""Equipment updates on PostgreSQL: concurrent updates of one device, and a
referencing insert during an update. Skipped without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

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


class RetiredSecret(Base):
    """Where a database-backed state source remembers retired secrets."""

    __tablename__ = "equipment_retired_secret"

    id: Mapped[int] = mapped_column(primary_key=True)
    equipment_id: Mapped[UUID] = mapped_column(
        sa.ForeignKey("equipment.id", ondelete="CASCADE"), nullable=False
    )
    value: Mapped[str] = mapped_column(sa.Text, nullable=False)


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


def service(
    session: Any,
    *,
    pause: tuple[asyncio.Event, asyncio.Event] | None = None,
    state: Any = None,
) -> EquipmentService:
    def unit_of_work() -> SQLAlchemyEquipmentUnitOfWork:
        uow = SQLAlchemyEquipmentUnitOfWork(session, Equipment)
        if pause is not None:
            uow.equipment = PausedAfterRead(uow.equipment, *pause)  # type: ignore[assignment]
        return uow

    return EquipmentService(
        registry=REGISTRY, unit_of_work=unit_of_work, state=state or EquipmentStateHub()
    )


class DatabaseRetiredSecrets(EquipmentStateHub):
    """The hub, remembering retired secrets in a table that references the
    equipment, from a connection of its own."""

    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__()
        self.engine = engine

    async def retire_secrets(self, equipment_id: UUID, secrets: Any) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(sa.text("SET LOCAL lock_timeout = '1500ms'"))
            await connection.execute(
                sa.insert(RetiredSecret),
                [{"equipment_id": equipment_id, "value": value} for value in secrets],
            )
        await super().retire_secrets(equipment_id, secrets)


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


@pytest.mark.asyncio
async def test_a_source_that_references_the_equipment_can_remember_during_an_update(
    engine: AsyncEngine,
) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    state = DatabaseRetiredSecrets(engine)
    async with sessions() as setup:
        created = await service(setup, state=state).create(
            provider_id="delonghi.ecam",
            name="Eletta",
            notes=None,
            config={"host": "coffee.local", "api_key": API_KEY},
        )
    equipment_id = UUID(str(created["id"]))
    state.record_event(equipment_id, kind="auth", summary="connected")

    async with sessions() as rotating:
        await asyncio.wait_for(
            service(rotating, state=state).update(
                equipment_id,
                name="Eletta",
                notes=None,
                config={"host": "coffee.local", "api_key": NEW_KEY},
            ),
            timeout=10,
        )

    async with engine.connect() as connection:
        remembered = (await connection.execute(sa.select(RetiredSecret.value))).scalars().all()
    assert remembered == [API_KEY], "the source remembered it rather than failing closed"
    assert [event.summary for event in await state.events(equipment_id, after=None, limit=10)] == [
        "connected"
    ]
