"""The head-schema contract sees drift on SQLite too, where SQLite can show it.

``test_schema_drift_postgres.py`` has the full set; SQLite keeps the source
text of what it stores, so a dropped or changed index predicate, a default
in another letter case and another ON UPDATE are compared there as well.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from inator_backend_kit import MetadataSchemaContract


def model() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table(
        "drift_users",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="Active"),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Index(
            "uq_drift_users_email_live",
            "email",
            unique=True,
            sqlite_where=sa.text("deleted_at IS NULL"),
        ),
    )
    sa.Table(
        "drift_notes",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("drift_users.id", ondelete="CASCADE", onupdate="RESTRICT"),
            nullable=False,
        ),
    )
    return metadata


USERS = (
    "CREATE TABLE drift_users (id INTEGER NOT NULL PRIMARY KEY, "
    "email VARCHAR(255) NOT NULL, status VARCHAR(16) DEFAULT {status} NOT NULL, "
    "deleted_at DATETIME)"
)
NOTES = (
    "CREATE TABLE drift_notes (id INTEGER NOT NULL PRIMARY KEY, user_id INTEGER NOT NULL, "
    "FOREIGN KEY(user_id) REFERENCES drift_users (id) ON DELETE CASCADE ON UPDATE {on_update})"
)
INDEX = "CREATE UNIQUE INDEX uq_drift_users_email_live ON drift_users (email){where}"


def _validate(
    *, status: str = "'Active'", on_update: str = "RESTRICT", where: str = " WHERE deleted_at IS NULL"
) -> None:
    engine = sa.create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(USERS.format(status=status))
            connection.exec_driver_sql(NOTES.format(on_update=on_update))
            connection.exec_driver_sql(INDEX.format(where=where))
            connection.exec_driver_sql(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('head1')")
        with engine.connect() as connection:
            MetadataSchemaContract.build(model())(connection, "head1")
    finally:
        engine.dispose()


def test_the_schema_the_metadata_describes_passes() -> None:
    _validate()


@pytest.mark.parametrize(
    "drift",
    [
        {"where": ""},
        {"where": " WHERE deleted_at IS NOT NULL"},
        {"status": "'ACTIVE'"},
        {"on_update": "CASCADE"},
    ],
    ids=["predicate dropped", "another predicate", "default case", "another ON UPDATE"],
)
def test_drift_is_refused(drift: dict[str, str]) -> None:
    with pytest.raises(RuntimeError, match="differ"):
        _validate(**drift)
