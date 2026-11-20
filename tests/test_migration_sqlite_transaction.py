"""A failed migration on SQLite leaves the database as it found it.

pysqlite ran DDL outside the transaction until the first DML statement, so a
revision that failed after its first INSERT rolled back the data and the
``alembic_version`` row but kept the tables it had created: the database
then sat at no revision with half a schema, and every retry died on "table
... already exists". PostgreSQL leaves nothing behind; SQLite must too.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from inator_backend_kit.migrations import AlembicMigrationRuntime, MigrationRuntimeConfig

REVISIONS = {
    "r1_ok.py": """
        import sqlalchemy as sa
        from alembic import op

        revision = "r1"
        down_revision = None

        def upgrade():
            op.create_table("first", sa.Column("id", sa.Integer, primary_key=True))
            op.execute("INSERT INTO first (id) VALUES (1)")
        """,
    "r2_fails.py": """
        import sqlalchemy as sa
        from alembic import op

        revision = "r2"
        down_revision = "r1"

        def upgrade():
            op.create_table("second", sa.Column("id", sa.Integer, primary_key=True))
            op.add_column("first", sa.Column("flag", sa.Integer, nullable=True))
            op.execute("INSERT INTO first (id, flag) VALUES (2, 1)")
            op.execute("INSERT INTO missing_table (id) VALUES (1)")
        """,
}


def _project(root: Path, database: Path) -> Path:
    scripts = root / "migrations"
    (scripts / "versions").mkdir(parents=True)
    (scripts / "env.py").write_text(
        "from inator_backend_kit import run_alembic_env\n\nrun_alembic_env(None)\n"
    )
    (scripts / "script.py.mako").write_text("")
    for name, source in REVISIONS.items():
        (scripts / "versions" / name).write_text(textwrap.dedent(source))
    ini = root / "alembic.ini"
    ini.write_text(
        "[alembic]\nscript_location = %(here)s/migrations\n"
        f"sqlalchemy.url = sqlite:///{database}\n"
    )
    return ini


def _left_behind(database: Path) -> tuple[list[str], list[str]]:
    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection:
            tables = sorted(sa.inspect(connection).get_table_names())
            versions = []
            if "alembic_version" in tables:
                versions = list(
                    connection.execute(sa.text("SELECT version_num FROM alembic_version"))
                    .scalars()
                    .all()
                )
    finally:
        engine.dispose()
    return [table for table in tables if table != "alembic_version"], versions


def test_a_failed_upgrade_leaves_nothing_and_fails_the_same_way_again(tmp_path: Path) -> None:
    database = tmp_path / "app.db"
    runtime = AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="txninator3000",
            database_url=f"sqlite+aiosqlite:///{database}",
            alembic_ini_path=_project(tmp_path, database),
        )
    )

    for _attempt in range(2):
        with pytest.raises(sa.exc.OperationalError, match="no such table: missing_table"):
            runtime.upgrade()
        assert _left_behind(database) == ([], [])


def test_alembic_run_through_the_kit_env_leaves_nothing_either(tmp_path: Path) -> None:
    database = tmp_path / "app.db"
    config = Config(str(_project(tmp_path, database)))

    with pytest.raises(sa.exc.OperationalError, match="no such table: missing_table"):
        command.upgrade(config, "head")

    assert _left_behind(database) == ([], [])
