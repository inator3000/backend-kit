"""``postgres_migrated_database``: the application's Alembic head, put back
before every test to what the migrations left. Skipped without
``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from inator_backend_kit.testing import MigratedTestDatabase

pytest_plugins = ["inator_backend_kit.testing"]

ENV = """
from inator_backend_kit import run_alembic_env

run_alembic_env(None)
"""

# Seed rows in two schemas, a child that references a seeded parent, a
# generated column, an identity, a serial and a free-standing sequence the
# migration has already advanced.
MIGRATION = '''
from alembic import op

revision = "0001"
down_revision = None


def upgrade():
    op.execute("CREATE SCHEMA ledger")
    op.execute(
        "CREATE TABLE kinds (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
        "name text NOT NULL UNIQUE)"
    )
    op.execute(
        "CREATE TABLE ledger.items (id bigserial PRIMARY KEY, "
        "kind_id bigint NOT NULL REFERENCES kinds (id), name text NOT NULL, "
        "name_lower text GENERATED ALWAYS AS (lower(name)) STORED)"
    )
    op.execute("CREATE TABLE notes (id bigserial PRIMARY KEY, body text)")
    op.execute("CREATE SEQUENCE ticket_numbers START 100")
    op.execute("SELECT nextval('ticket_numbers')")
    op.execute("INSERT INTO kinds (name) VALUES ('fruit'), ('tool')")
    op.execute(
        "INSERT INTO ledger.items (kind_id, name) "
        "SELECT id, 'Äpfel' FROM kinds WHERE name = 'fruit'"
    )
'''


@pytest.fixture(scope="session")
def postgres_alembic_config(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("alembic-project")
    (root / "migrations" / "versions").mkdir(parents=True)
    (root / "migrations" / "env.py").write_text(textwrap.dedent(ENV))
    (root / "migrations" / "versions" / "0001_seed.py").write_text(MIGRATION)
    ini = root / "alembic.ini"
    ini.write_text("[alembic]\nscript_location = %(here)s/migrations\n")
    return ini


async def _state(url: str) -> dict[str, object]:
    engine = create_async_engine(make_url(url).set(drivername="postgresql+asyncpg"))
    try:
        async with engine.connect() as connection:

            async def rows(statement: str) -> list[tuple[object, ...]]:
                return [tuple(row) for row in await connection.execute(sa.text(statement))]

            return {
                "head": await connection.scalar(
                    sa.text("SELECT version_num FROM alembic_version")
                ),
                "kinds": await rows("SELECT id, name FROM kinds ORDER BY id"),
                "items": await rows(
                    "SELECT id, kind_id, name, name_lower FROM ledger.items ORDER BY id"
                ),
                "notes": await rows("SELECT id, body FROM notes"),
            }
    finally:
        await engine.dispose()


SEEDED = {
    "head": "0001",
    "kinds": [(1, "fruit"), (2, "tool")],
    "items": [(1, 1, "Äpfel", "äpfel")],
    "notes": [],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("round_", [1, 2])
async def test_each_test_starts_from_what_the_migrations_left(
    postgres_migrated_database: str, round_: int
) -> None:
    assert await _state(postgres_migrated_database) == SEEDED

    # Written and committed through the test's own engine, as application
    # code does; the next round must not see any of it.
    engine = create_async_engine(
        make_url(postgres_migrated_database).set(drivername="postgresql+asyncpg")
    )
    try:
        async with engine.begin() as connection:
            kind = await connection.scalar(
                sa.text("INSERT INTO kinds (name) VALUES ('toy') RETURNING id")
            )
            item = await connection.scalar(
                sa.text(
                    "INSERT INTO ledger.items (kind_id, name) VALUES (:kind, 'Ball') "
                    "RETURNING id"
                ),
                {"kind": kind},
            )
            note = await connection.scalar(
                sa.text("INSERT INTO notes (body) VALUES ('x') RETURNING id")
            )
            ticket = await connection.scalar(sa.text("SELECT nextval('ticket_numbers')"))
            await connection.execute(sa.text("DELETE FROM ledger.items WHERE id = 1"))
    finally:
        await engine.dispose()

    # Every sequence is back where the migrations left it.
    assert (kind, item, note, ticket) == (3, 2, 1, 101)


def test_the_session_database_is_one_database_at_the_head(
    postgres_migrated_session_database: MigratedTestDatabase,
    postgres_migrated_database: str,
) -> None:
    assert postgres_migrated_database == postgres_migrated_session_database.url
    assert make_url(postgres_migrated_database).drivername == make_url(
        postgres_migrated_session_database.url
    ).drivername
