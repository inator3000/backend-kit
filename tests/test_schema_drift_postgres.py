"""PostgreSQL proof that the head-schema contract sees real drift, and only that.

``MetadataSchemaContract`` is the release gate's "the database is what this
release runs on". It passed a partial unique index rebuilt as a full one
(uniqueness of live rows became uniqueness of all rows), an index with
another predicate or expression, a default differing in letter case, a CHECK
with another expression and a foreign key with another ON UPDATE. Skipped
unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL is set; in CI the
``postgres-release-gate`` job sets it and fails if a test is skipped.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from inator_backend_kit import MetadataSchemaContract

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


def model(*, autoincrement: bool | str = False) -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table(
        "drift_users",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=autoincrement),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="Active"),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Index(
            "uq_drift_users_email_live",
            "email",
            unique=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
            sqlite_where=sa.text("deleted_at IS NULL"),
        ),
        sa.Index("ix_drift_users_lower_email", sa.text("lower(email)")),
        sa.Index(
            "ix_drift_users_staff",
            "email",
            # PostgreSQL prints the IN on a varchar column differently once
            # that print is made again (a restore), and the % reaches a
            # format-style driver: the restore test drives both.
            postgresql_where=sa.text("email LIKE '%@staff.example' AND role IN ('admin', 'member')"),
        ),
        sa.CheckConstraint("role IN ('admin', 'member')", name="ck_drift_users_role"),
    )
    sa.Table(
        "drift_notes",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=autoincrement),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey(
                "drift_users.id",
                name="fk_drift_notes_user",
                ondelete="CASCADE",
                onupdate="RESTRICT",
            ),
            nullable=False,
        ),
        sa.Column("rank", sa.Integer, nullable=False),
        sa.CheckConstraint("rank BETWEEN 0 AND 100", name="ck_drift_notes_rank"),
    )
    return metadata


DRIFT = {
    "partial unique index rebuilt as a full one": [
        "DROP INDEX uq_drift_users_email_live",
        "CREATE UNIQUE INDEX uq_drift_users_email_live ON drift_users (email)",
    ],
    "partial unique index with another predicate": [
        "DROP INDEX uq_drift_users_email_live",
        "CREATE UNIQUE INDEX uq_drift_users_email_live ON drift_users (email) "
        "WHERE deleted_at IS NOT NULL",
    ],
    "expression index on another expression": [
        "DROP INDEX ix_drift_users_lower_email",
        "CREATE INDEX ix_drift_users_lower_email ON drift_users (upper(email))",
    ],
    "default differing in letter case": [
        "ALTER TABLE drift_users ALTER COLUMN status SET DEFAULT 'ACTIVE'",
    ],
    "CHECK with another expression": [
        "ALTER TABLE drift_notes DROP CONSTRAINT ck_drift_notes_rank",
        "ALTER TABLE drift_notes ADD CONSTRAINT ck_drift_notes_rank CHECK (rank >= 100)",
    ],
    "foreign key with another ON UPDATE": [
        "ALTER TABLE drift_notes DROP CONSTRAINT fk_drift_notes_user",
        "ALTER TABLE drift_notes ADD CONSTRAINT fk_drift_notes_user FOREIGN KEY (user_id) "
        "REFERENCES drift_users (id) ON DELETE CASCADE ON UPDATE CASCADE",
    ],
}

# Spelled differently from SQLAlchemy's DDL, the same to PostgreSQL.
EQUIVALENT = [
    "DROP INDEX uq_drift_users_email_live",
    "CREATE UNIQUE INDEX uq_drift_users_email_live ON public.drift_users "
    "USING btree (email) WHERE (deleted_at IS NULL)",
    "ALTER TABLE drift_users DROP CONSTRAINT ck_drift_users_role",
    "ALTER TABLE drift_users ADD CONSTRAINT ck_drift_users_role "
    "CHECK (((role) IN ('admin','member')))",
    "ALTER TABLE drift_notes DROP CONSTRAINT ck_drift_notes_rank",
    "ALTER TABLE drift_notes ADD CONSTRAINT ck_drift_notes_rank "
    "CHECK ((rank >= 0) AND (rank <= 100))",
]


@pytest.fixture
def server() -> Iterator[Engine]:
    server_url = sa.make_url(POSTGRES_URL).set(drivername="postgresql+psycopg2")
    server = sa.create_engine(server_url, isolation_level="AUTOCOMMIT")
    name = f"schema_drift_{secrets.token_hex(6)}"
    try:
        with server.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        database = sa.create_engine(server_url.set(database=name))
        try:
            yield database
        finally:
            database.dispose()
            with server.connect() as connection:
                connection.execute(sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        server.dispose()


def _validate(engine: Engine, statements: list[str], *, autoincrement: bool | str = False) -> None:
    metadata = model(autoincrement=autoincrement)
    with engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE IF EXISTS drift_notes, drift_users, alembic_version")
        metadata.create_all(connection)
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY);"
            "INSERT INTO alembic_version VALUES ('head1')"
        )
        for statement in statements:
            connection.exec_driver_sql(statement)
    with engine.begin() as connection:
        MetadataSchemaContract.build(metadata)(connection, "head1")
        # The twin the comparison builds is gone afterwards.
        assert connection.execute(
            sa.text("SELECT count(*) FROM pg_class WHERE relname LIKE :twin"),
            {"twin": "inator%twin%"},
        ).scalar() == 0


def test_the_schema_the_metadata_makes_passes(server: Engine) -> None:
    _validate(server, [])


@pytest.mark.parametrize("name", sorted(DRIFT))
def test_drift_is_refused(server: Engine, name: str) -> None:
    with pytest.raises(RuntimeError, match="differ"):
        _validate(server, DRIFT[name])


def test_an_equivalent_spelling_passes(server: Engine) -> None:
    _validate(server, EQUIVALENT)


def test_a_serial_integer_key_passes(server: Engine) -> None:
    # IntegerPrimaryKeyMixin's shape: PostgreSQL reflects nextval(...) as
    # the default the metadata leaves to the database.
    _validate(server, [], autoincrement="auto")


def test_a_read_only_check_still_compares_what_it_can(server: Engine) -> None:
    metadata = model()
    with server.begin() as connection:
        metadata.create_all(connection)
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY);"
            "INSERT INTO alembic_version VALUES ('head1')"
        )
        for statement in DRIFT["partial unique index rebuilt as a full one"]:
            connection.exec_driver_sql(statement)
    with server.begin() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        with pytest.raises(RuntimeError, match="uq_drift_users_email_live"):
            MetadataSchemaContract.build(metadata)(connection, "head1")


def _restored_from_own_definitions(engine: Engine) -> list[str]:
    """Each CHECK and index dropped and made again from the server's own
    definition, as a pg_dump restore or a migration that re-adds constraints
    from ``pg_get_constraintdef`` (healthinator's UUIDv7 rewrite) does."""

    with engine.begin() as connection:
        checks = connection.execute(
            sa.text(
                "SELECT c.conrelid::regclass::text, c.conname, pg_get_constraintdef(c.oid) "
                "FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid "
                "WHERE c.contype = 'c' AND r.relname LIKE 'drift_%' ORDER BY 1, 2"
            )
        ).all()
        indexes = connection.execute(
            sa.text(
                "SELECT i.relname, pg_get_indexdef(i.oid) FROM pg_index x "
                "JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class r ON r.oid = x.indrelid "
                "WHERE r.relname LIKE 'drift_%' AND NOT x.indisprimary ORDER BY 1"
            )
        ).all()
    statements: list[str] = []
    for table, name, definition in checks:
        statements.append(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
        statements.append(f"ALTER TABLE {table} ADD CONSTRAINT {name} {definition}")
    for name, definition in indexes:
        statements.append(f"DROP INDEX {name}")
        statements.append(definition)
    return [statement.replace("%", "%%") for statement in statements]


def test_a_schema_restored_from_its_own_definitions_passes(server: Engine) -> None:
    # PostgreSQL prints `role IN (...)` on a varchar column as
    # `(role)::text = ANY ((ARRAY[...])::text[])`, and the same CHECK re-added
    # from that text as `ANY (ARRAY[(...)::text, ...])`: still the same
    # constraint, so the contract must not call it drift.
    _validate(server, [])
    _validate(server, _restored_from_own_definitions(server))
