"""Keyset pages over a server-default ``created_at`` list every row once on SQLite.

SQLite's ``CURRENT_TIMESTAMP`` stored ``2026-11-19 00:51:51`` while
SQLAlchemy binds a cursor's datetime as ``2026-11-19 00:51:51.000000``. As
text the two never compared equal, so rows created in one second came back
on every page (descending, for ever) or were never listed (ascending).
"""

from __future__ import annotations

from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import CreateTable

from inator_backend_kit import MetadataSchemaContract
from inator_backend_kit.database import create_async_session_bundle
from inator_backend_kit.datetimes import as_utc
from inator_backend_kit.models import CreatedAtMixin, UpdatedAtMixin, UUIDv7PrimaryKeyMixin
from inator_backend_kit.pagination import CursorCodec, apply_keyset, build_cursor_page


class Base(DeclarativeBase):
    pass


class Event(UUIDv7PrimaryKeyMixin, CreatedAtMixin, UpdatedAtMixin, Base):
    __tablename__ = "same_second_events"
    name: Mapped[str] = mapped_column(sa.String(16))


CODEC = CursorCodec(namespace="events", sort="created", key_types=(datetime, str))


async def _walk(bundle, direction: str) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor = None
    while len(pages) < 8:
        async with bundle.session_factory() as db:
            values = None
            if cursor:
                at, ident = CODEC.decode(cursor)
                values = (at, ident)
            statement = apply_keyset(
                sa.select(Event),
                columns=[Event.created_at, Event.name],
                page_size=2,
                values=values,
                direction=direction,
            )
            rows = (await db.execute(statement)).scalars().all()
        page = build_cursor_page(
            rows,
            page_size=2,
            cursor_for=lambda row: CODEC.encode(as_utc(row.created_at), row.name),
        )
        pages.append([row.name for row in page.items])
        if not page.has_more:
            break
        cursor = page.next_cursor
    return pages


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["desc", "asc"])
async def test_rows_created_in_one_second_are_each_listed_once(tmp_path, direction: str) -> None:
    bundle = create_async_session_bundle(f"sqlite+aiosqlite:///{tmp_path / 'e.db'}")
    try:
        async with bundle.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with bundle.session_factory() as db:
            db.add_all([Event(name=f"e{i}") for i in range(5)])  # one statement, one second
            await db.commit()

        pages = await _walk(bundle, direction)
    finally:
        await bundle.dispose()

    names = [name for page in pages for name in page]
    assert sorted(names) == [f"e{i}" for i in range(5)], pages
    assert len(names) == 5, pages


def _contract_accepts(ddl_default: str) -> None:
    """A SQLite table made with ``ddl_default`` passes the mixin's contract."""

    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE TABLE same_second_events (id CHAR(32) NOT NULL PRIMARY KEY, "
                f"created_at DATETIME DEFAULT {ddl_default} NOT NULL, "
                f"updated_at DATETIME DEFAULT {ddl_default} NOT NULL, "
                "name VARCHAR(16) NOT NULL)"
            )
            connection.exec_driver_sql(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('head1')")
        with engine.connect() as connection:
            MetadataSchemaContract.build(Base.metadata)(connection, "head1")
    finally:
        engine.dispose()


def test_the_schema_contract_takes_a_sqlite_database_made_either_way() -> None:
    _contract_accepts("CURRENT_TIMESTAMP")
    _contract_accepts("(strftime('%Y-%m-%d %H:%M:%f000', 'now'))")


def test_postgresql_ddl_is_unchanged_so_no_migration_is_needed() -> None:
    ddl = str(CreateTable(Event.__table__).compile(dialect=postgresql.dialect()))
    assert "created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
    assert "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL" in ddl
