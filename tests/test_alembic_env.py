"""``run_alembic_env``: one call replaces an application's Alembic ``env.py``.

Ten applications carried seven different ``env.py`` texts, and six of them
migrated SQLite without foreign keys, so a migration's data step that
orphaned rows passed in tests and failed on PostgreSQL.
"""

from __future__ import annotations

import io
import textwrap
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

ENV = """
import sqlalchemy as sa

from inator_backend_kit import run_alembic_env

metadata = sa.MetaData()
run_alembic_env(metadata, database_url={url!r})
"""

MIGRATION = """
import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("parent", sa.Column("id", sa.Integer, primary_key=True))
    op.create_table(
        "child",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parent_id", sa.Integer, sa.ForeignKey("parent.id"), nullable=False),
    )
    op.execute("INSERT INTO parent (id) VALUES (1)")
    op.execute("INSERT INTO child (id, parent_id) VALUES (1, {parent_id})")


def downgrade():
    op.drop_table("child")
    op.drop_table("parent")
"""


def _project(tmp_path: Path, *, parent_id: int) -> tuple[Config, Path]:
    database = tmp_path / "app.sqlite3"
    scripts = tmp_path / "migrations"
    (scripts / "versions").mkdir(parents=True)
    (scripts / "env.py").write_text(
        textwrap.dedent(ENV.format(url=f"sqlite+aiosqlite:///{database}"))
    )
    (scripts / "versions" / "0001_parents.py").write_text(
        textwrap.dedent(MIGRATION.format(parent_id=parent_id))
    )
    ini = tmp_path / "alembic.ini"
    ini.write_text(
        "[alembic]\nscript_location = %(here)s/migrations\n"
        "sqlalchemy.url = sqlite:///unused.db\n"
    )
    return Config(str(ini)), database


def test_a_migration_that_orphans_a_row_fails_on_sqlite(tmp_path: Path) -> None:
    config, _database = _project(tmp_path, parent_id=2)

    with pytest.raises(sa.exc.IntegrityError, match="FOREIGN KEY"):
        command.upgrade(config, "head")


def test_a_valid_migration_runs_against_the_async_url_given(tmp_path: Path) -> None:
    config, database = _project(tmp_path, parent_id=1)

    command.upgrade(config, "head")

    engine = sa.create_engine(f"sqlite:///{database}")
    try:
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == "0001"
            assert connection.scalar(sa.text("SELECT count(*) FROM child")) == 1
    finally:
        engine.dispose()


def test_offline_mode_renders_sql(tmp_path: Path) -> None:
    config, database = _project(tmp_path, parent_id=1)
    rendered = io.StringIO()
    config.stdout = rendered

    with redirect_stdout(rendered):
        command.upgrade(config, "head", sql=True)

    assert "CREATE TABLE child" in rendered.getvalue()
    assert not database.exists()
