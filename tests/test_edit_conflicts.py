"""Two people edit one record: the second save gets a coded 409 with who and when.

PostgreSQL runs only with INATOR_BACKEND_KIT_TEST_POSTGRES_URL; the scratch
database is created and dropped by the test.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import String, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.edit_conflicts import (
    RECORD_CHANGED,
    RecordChanged,
    changed_since,
    mark_changed,
    refuse_if_changed,
)
from inator_backend_kit.errors import ErrorKind
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)
from inator_backend_kit.models import (
    UpdatedAtMixin,
    UUIDv7ActorAuditMixin,
    UUIDv7AuthUserMixin,
    UUIDv7PrimaryKeyMixin,
)
from inator_backend_kit.testing import (
    create_test_database,
    drop_test_database,
    sqlite_test_engine,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
ON_POSTGRESQL = pytest.param(
    "postgresql",
    marks=pytest.mark.skipif(
        not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set"
    ),
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class Person(UUIDv7PrimaryKeyMixin, UpdatedAtMixin, UUIDv7ActorAuditMixin, Base):
    __tablename__ = "people"

    name: Mapped[str] = mapped_column(String(100))


@pytest_asyncio.fixture(params=["sqlite", ON_POSTGRESQL])
async def engine(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    url = None
    if request.param == "sqlite":
        engine = sqlite_test_engine(tmp_path / "app.db")
    else:
        url = await asyncio.to_thread(create_test_database, POSTGRES_URL)
        engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    try:
        yield engine
    finally:
        await engine.dispose()
        if url is not None:
            await asyncio.to_thread(drop_test_database, url)


@pytest_asyncio.fixture
async def people(engine: AsyncEngine) -> SimpleNamespace:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        olena = User(username="olena", password_hash="x")
        petro = User(username="petro", password_hash="x")
        db.add_all([olena, petro])
        await db.flush()
        person = Person(name="Sofia", updated_by_id=olena.id)
        db.add(person)
        await db.commit()
        await db.refresh(person)
        return SimpleNamespace(
            olena=olena.id, petro=petro.id, id=person.id, opened=person.updated_at
        )


async def _save(
    engine: AsyncEngine, person_id: UUID, name: str, seen: datetime | None, actor: UUID
) -> datetime:
    async with AsyncSession(engine, expire_on_commit=False) as db:
        person = (
            await db.execute(select(Person).where(Person.id == person_id).with_for_update())
        ).scalar_one()
        await refuse_if_changed(db, person, seen, actor_id=actor, user_model=User)
        person.name = name
        mark_changed(person, actor)
        await db.commit()
        await db.refresh(person)
        return person.updated_at


@pytest.mark.asyncio
async def test_the_second_save_is_refused_and_names_who_was_first(
    engine: AsyncEngine, people: SimpleNamespace
) -> None:
    await _save(engine, people.id, "Sofiia", people.opened, people.petro)

    with pytest.raises(RecordChanged) as conflict:
        await _save(engine, people.id, "Sophie", people.opened, people.olena)

    assert conflict.value.params["changed_by"] == "petro"
    assert conflict.value.params["changed_by_you"] is False
    async with AsyncSession(engine, expire_on_commit=False) as db:
        person = await db.get(Person, people.id)
        assert person is not None and person.name == "Sofiia"
        # After a reload the same person can save.
        reloaded = person.updated_at
    await _save(engine, people.id, "Sophie", reloaded, people.olena)

    # Their own other tab is told apart.
    with pytest.raises(RecordChanged) as own:
        await _save(engine, people.id, "Sofi", reloaded, people.olena)
    assert own.value.params["changed_by_you"] is True


@pytest.mark.asyncio
async def test_a_client_that_sends_no_time_is_not_checked(
    engine: AsyncEngine, people: SimpleNamespace
) -> None:
    await _save(engine, people.id, "Sofiia", people.opened, people.petro)
    await _save(engine, people.id, "Sophie", None, people.olena)


@pytest.mark.parametrize("engine", [ON_POSTGRESQL], indirect=True)
@pytest.mark.asyncio
async def test_two_saves_at_once_cannot_both_pass(
    engine: AsyncEngine, people: SimpleNamespace
) -> None:
    outcomes = await asyncio.gather(
        *(
            _save(engine, people.id, f"name {number}", people.opened, people.petro)
            for number in range(5)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, datetime) for outcome in outcomes) == 1
    assert sum(isinstance(outcome, RecordChanged) for outcome in outcomes) == 4


@pytest.mark.asyncio
async def test_the_answer_is_a_coded_409() -> None:
    app = FastAPI()
    install_application_error_handler(
        app, catalog={RECORD_CHANGED: application_error_http_spec(ErrorKind.CONFLICT)}
    )

    @app.put("/people")
    async def save() -> None:
        raise RecordChanged(
            datetime(2026, 12, 22, 16, 5, 1, 250, tzinfo=timezone(timedelta(hours=2))),
            changed_by="petro",
        )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://app") as client:
        response = await client.put("/people")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "record_changed"
    assert detail["params"] == {
        "changed_at": "2026-12-22T14:05:01.000250Z",
        "changed_by": "petro",
        "changed_by_you": False,
    }


def test_the_time_a_form_got_is_compared_whatever_its_zone() -> None:
    stored = datetime(2026, 12, 22, 14, 5, 1, 250)  # SQLite: UTC without a zone
    row = SimpleNamespace(updated_at=stored)
    same = datetime(2026, 12, 22, 16, 5, 1, 250, tzinfo=timezone(timedelta(hours=2)))

    assert not changed_since(row, same)
    assert changed_since(row, same - timedelta(microseconds=1))


def test_an_edit_always_moves_the_time_and_needs_no_author_column() -> None:
    ahead = datetime.now(timezone.utc) + timedelta(hours=1)
    row = SimpleNamespace(updated_at=ahead)

    mark_changed(row, uuid4())

    assert row.updated_at > ahead
    assert not hasattr(row, "updated_by_id")


@pytest.mark.asyncio
async def test_a_removed_account_or_a_row_without_an_author_gives_no_name() -> None:
    row = SimpleNamespace(updated_at=datetime.now(timezone.utc))
    with pytest.raises(RecordChanged) as conflict:
        await refuse_if_changed(
            None,  # type: ignore[arg-type]  # nobody to look up
            row,
            row.updated_at - timedelta(seconds=1),
            actor_id=uuid4(),
            user_model=User,
        )
    assert conflict.value.params["changed_by"] is None
    assert conflict.value.params["changed_by_you"] is False
