from __future__ import annotations

from collections.abc import Callable
import hashlib
from pathlib import Path
import socket
import sqlite3
import textwrap
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

import inator_backend_kit.migrations as migration_module
from inator_backend_kit.migrations import (
    AlembicMigrationRuntime,
    MigrationOperation,
    MigrationPreflightContext,
    MigrationRuntimeConfig,
    auto_migrate_enabled,
    migration_advisory_lock_id,
    parse_auto_migrate,
    resolve_sync_database_url,
    run_migration_entrypoint,
)


def _write_alembic_project(root: Path) -> tuple[Path, str]:
    scripts = root / "migrations"
    versions = scripts / "versions"
    versions.mkdir(parents=True)
    (scripts / "env.py").write_text(
        textwrap.dedent(
            """
            from alembic import context
            from sqlalchemy import engine_from_config, pool

            config = context.config

            def run_with_connection(connection):
                context.configure(connection=connection)
                with context.begin_transaction():
                    context.run_migrations()

            def run_online():
                external = config.attributes.get("connection")
                if external is not None:
                    run_with_connection(external)
                    return
                engine = engine_from_config(
                    config.get_section(config.config_ini_section, {}),
                    prefix="sqlalchemy.",
                    poolclass=pool.NullPool,
                )
                with engine.connect() as connection:
                    run_with_connection(connection)

            if context.is_offline_mode():
                raise RuntimeError("offline migrations are not used by this test")
            run_online()
            """
        ).strip()
        + "\n"
    )
    (scripts / "script.py.mako").write_text("")
    revision = "0001_create_widgets"
    (versions / "0001_create_widgets.py").write_text(
        textwrap.dedent(
            f"""
            from alembic import op
            import sqlalchemy as sa

            revision = {revision!r}
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                op.create_table(
                    "widgets",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("name", sa.String(100), nullable=False),
                )

            def downgrade():
                op.drop_table("widgets")
            """
        ).strip()
        + "\n"
    )
    ini_path = root / "alembic.ini"
    ini_path.write_text(
        textwrap.dedent(
            """
            [alembic]
            script_location = %(here)s/migrations
            sqlalchemy.url = sqlite:///unused.db
            """
        ).strip()
        + "\n"
    )
    return ini_path, revision


def _runtime(
    tmp_path: Path,
    *,
    head_schema_validator: Callable[[Connection, str], None] | None = None,
    preflight_validator: (
        Callable[[Connection, MigrationPreflightContext], None] | None
    ) = None,
    sqlite_foreign_keys: bool | None = None,
) -> tuple[AlembicMigrationRuntime, Path, str]:
    ini_path, revision = _write_alembic_project(tmp_path)
    database_path = tmp_path / "database.sqlite3"
    runtime = AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="testinator3000",
            database_url=f"sqlite+aiosqlite:///{database_path}",
            alembic_ini_path=ini_path,
            connect_attempts=3,
            connect_interval_seconds=0,
        ),
        head_schema_validator=head_schema_validator,
        preflight_validator=preflight_validator,
        **({} if sqlite_foreign_keys is None else {"sqlite_foreign_keys": sqlite_foreign_keys}),
    )
    return runtime, database_path, revision


@pytest.mark.parametrize("value", [None, "1", "TRUE", " yes ", "On"])
def test_parse_auto_migrate_accepts_enabled_values(value: str | None) -> None:
    assert parse_auto_migrate(value) is True


@pytest.mark.parametrize("value", ["0", "FALSE", " no ", "Off"])
def test_parse_auto_migrate_accepts_disabled_values(value: str) -> None:
    assert parse_auto_migrate(value) is False


@pytest.mark.parametrize("value", ["", "enabled", "2", "null"])
def test_parse_auto_migrate_rejects_ambiguous_values(value: str) -> None:
    with pytest.raises(RuntimeError, match="AUTO_MIGRATE"):
        parse_auto_migrate(value)


def test_auto_migrate_defaults_to_enabled_only_when_unset() -> None:
    assert auto_migrate_enabled({}) is True
    assert auto_migrate_enabled({"AUTO_MIGRATE": "0"}) is False


def test_sync_url_resolution_uses_explicit_synchronous_drivers() -> None:
    postgres = resolve_sync_database_url(
        "postgresql+asyncpg://user:secret@database/app"
    )
    sqlite = resolve_sync_database_url("sqlite+aiosqlite:////tmp/app.sqlite3")

    assert postgres.drivername == "postgresql+psycopg2"
    assert postgres.password == "secret"
    assert sqlite.drivername == "sqlite+pysqlite"

    with pytest.raises(RuntimeError, match="Unsupported database backend"):
        resolve_sync_database_url("mysql+aiomysql://database/app")


def _psycopg2_connection_options(url: sa.engine.URL) -> dict[str, str]:
    """What libpq makes of the URL, without a server: the DSN psycopg2 would
    hand to it, parsed by libpq itself, which refuses an unknown option."""

    psycopg2_extensions = pytest.importorskip("psycopg2.extensions")
    _args, options = sa.create_engine(url).dialect.create_connect_args(url)
    return psycopg2_extensions.parse_dsn(psycopg2_extensions.make_dsn(**options))


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ("ssl=require", {"sslmode": "require"}),
        ("ssl=true", {"sslmode": "require"}),
        ("sslmode=verify-full&sslrootcert=/ca.crt", {"sslmode": "verify-full", "sslrootcert": "/ca.crt"}),
        ("ssl=disable&prepared_statement_cache_size=0", {"sslmode": "disable"}),
        ("prepared_statement_cache_size=0&command_timeout=30", {}),
        ("timeout=7&application_name=api", {"connect_timeout": "7", "application_name": "api"}),
    ],
)
def test_an_asyncpg_url_option_reaches_the_migration_as_libpq_spells_it(
    options: str, expected: dict[str, str]
) -> None:
    url = resolve_sync_database_url(f"postgresql+asyncpg://user:secret@database/app?{options}")

    parsed = _psycopg2_connection_options(url)

    assert {key: parsed[key] for key in parsed if key not in {"host", "dbname", "user", "password"}} == expected


@pytest.mark.parametrize("timeout", ["7.5", "0.2", "7"])
def test_an_asyncpg_connect_timeout_is_one_libpq_accepts(timeout: str) -> None:
    # asyncpg takes a fractional timeout; libpq only whole seconds, and it
    # checks them when it connects, not when it parses the DSN. A closed
    # port answers before any timeout, so the error says which one it was.
    psycopg2 = pytest.importorskip("psycopg2")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = resolve_sync_database_url(
        f"postgresql+asyncpg://user:secret@127.0.0.1:{port}/app?timeout={timeout}"
    )
    _args, options = sa.create_engine(url).dialect.create_connect_args(url)

    with pytest.raises(psycopg2.OperationalError) as refused:
        psycopg2.connect(**options)

    assert "Connection refused" in str(refused.value), str(refused.value)


@pytest.mark.parametrize("timeout", ["soon", "0", "-1", "nan", "inf"])
def test_a_timeout_option_that_is_not_seconds_is_refused_by_name(timeout: str) -> None:
    with pytest.raises(RuntimeError, match="option timeout must be"):
        resolve_sync_database_url(
            f"postgresql+asyncpg://user:secret@database/app?timeout={timeout}"
        )


def test_an_ssl_option_libpq_has_no_mode_for_is_refused_by_name() -> None:
    with pytest.raises(RuntimeError, match="option ssl must be one of"):
        resolve_sync_database_url("postgresql+asyncpg://user:secret@database/app?ssl=maybe")


def test_two_tls_modes_that_differ_are_refused_instead_of_one_dropped() -> None:
    with pytest.raises(RuntimeError, match="contradict"):
        resolve_sync_database_url(
            "postgresql+asyncpg://user:secret@database/app?ssl=verify-full&sslmode=disable"
        )


def test_sqlite_runtime_enables_foreign_keys_on_every_connection(
    tmp_path: Path,
) -> None:
    runtime, _database_path, _revision = _runtime(tmp_path)
    engine = runtime._create_engine()
    try:
        with engine.connect() as connection:
            assert connection.scalar(sa.text("PRAGMA foreign_keys")) == 1
    finally:
        engine.dispose()


def _record_foreign_keys_in_the_revision(tmp_path: Path) -> None:
    """The project's revision stores what ``PRAGMA foreign_keys`` says inside it."""

    (tmp_path / "migrations" / "versions" / "0001_create_widgets.py").write_text(
        textwrap.dedent(
            """
            from alembic import op
            import sqlalchemy as sa

            revision = "0001_create_widgets"
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                bind = op.get_bind()
                seen = bind.exec_driver_sql("PRAGMA foreign_keys").scalar()
                op.create_table("seen", sa.Column("foreign_keys", sa.Integer()))
                bind.exec_driver_sql(f"INSERT INTO seen VALUES ({int(seen)})")

            def downgrade():
                op.drop_table("seen")
            """
        ).strip()
        + "\n"
    )


def _seen_foreign_keys(database_path: Path) -> int:
    with sqlite3.connect(database_path) as connection:
        return connection.execute("SELECT foreign_keys FROM seen").fetchone()[0]


def test_a_sqlite_upgrade_runs_with_foreign_keys_on_by_default(tmp_path: Path) -> None:
    runtime, database_path, revision = _runtime(tmp_path)
    _record_foreign_keys_in_the_revision(tmp_path)

    assert runtime.upgrade() == revision
    assert _seen_foreign_keys(database_path) == 1


def test_a_sqlite_upgrade_can_run_with_foreign_keys_off(tmp_path: Path) -> None:
    """An application whose revisions rebuild parent tables (Alembic batch
    ``recreate="always"``) turns enforcement off for the upgrade: SQLite reads
    the pragma only outside a transaction, so it is set when the runtime's
    connection opens, before the upgrade's ``BEGIN``."""

    runtime, database_path, revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    _record_foreign_keys_in_the_revision(tmp_path)

    assert runtime.upgrade() == revision
    assert _seen_foreign_keys(database_path) == 0


def test_foreign_keys_off_holds_on_a_sqlite_that_enforces_them_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A SQLite built with SQLITE_DEFAULT_FOREIGN_KEYS=1 opens connections with
    enforcement on: the runtime says OFF rather than leaving the default."""

    create_engine = sa.create_engine

    def enforcing_engine(*args: Any, **kwargs: Any) -> sa.Engine:
        engine = create_engine(*args, **kwargs)

        @sa.event.listens_for(engine, "connect")
        def _enforce(dbapi_connection: Any, _record: Any) -> None:
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

        return engine

    monkeypatch.setattr(sa, "create_engine", enforcing_engine)
    runtime, database_path, revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    _record_foreign_keys_in_the_revision(tmp_path)

    assert runtime.upgrade() == revision
    assert _seen_foreign_keys(database_path) == 0


def _orphan_revision(tmp_path: Path) -> None:
    (tmp_path / "migrations" / "versions" / "0001_create_widgets.py").write_text(
        textwrap.dedent(
            """
            from alembic import op
            import sqlalchemy as sa

            revision = "0001_create_widgets"
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                op.create_table("racks", sa.Column("id", sa.Integer(), primary_key=True))
                op.create_table(
                    "widgets",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("rack_id", sa.Integer(), sa.ForeignKey("racks.id")),
                )
                op.get_bind().exec_driver_sql("INSERT INTO widgets VALUES (1, 42)")

            def downgrade():
                op.drop_table("widgets")
                op.drop_table("racks")
            """
        ).strip()
        + "\n"
    )


def test_a_sqlite_upgrade_with_foreign_keys_off_that_leaves_orphans_is_rolled_back(
    tmp_path: Path,
) -> None:
    """Enforcement off is SQLite's table-rebuild procedure, whose last step is
    ``PRAGMA foreign_key_check``: an orphan the revision left refuses the
    upgrade, which leaves nothing behind."""

    runtime, database_path, _revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    _orphan_revision(tmp_path)

    with pytest.raises(RuntimeError, match="1 new foreign-key violation"):
        runtime.upgrade()

    with sqlite3.connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert not tables & {"widgets", "racks", "alembic_version"}


def _write_revision(tmp_path: Path, name: str, body: str) -> None:
    (tmp_path / "migrations" / "versions" / f"{name}.py").write_text(
        textwrap.dedent(body).strip() + "\n"
    )


def _widgets_with_an_old_orphan(tmp_path: Path) -> tuple[AlembicMigrationRuntime, Path]:
    """At ``0001``: ``widgets`` (a String(36) primary key, so no INTEGER
    PRIMARY KEY rowid alias) with a gap from a delete, ``w-b`` on rack 1 and
    ``w-orphan`` on a rack that does not exist."""

    runtime, database_path, _revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    _write_revision(
        tmp_path,
        "0001_create_widgets",
        """
        from alembic import op
        import sqlalchemy as sa

        revision = "0001_create_widgets"
        down_revision = None
        branch_labels = None
        depends_on = None

        def upgrade():
            op.create_table("racks", sa.Column("id", sa.Integer(), primary_key=True))
            op.create_table(
                "widgets",
                sa.Column("id", sa.String(36), primary_key=True),
                sa.Column("rack_id", sa.Integer(), sa.ForeignKey("racks.id")),
            )

        def downgrade():
            op.drop_table("widgets")
            op.drop_table("racks")
        """,
    )
    assert runtime.upgrade() == "0001_create_widgets"
    with sqlite3.connect(database_path) as connection:
        connection.execute("INSERT INTO racks VALUES (1)")
        connection.executemany(
            "INSERT INTO widgets VALUES (?, ?)",
            [("w-a", 1), ("w-b", 1), ("w-orphan", 42)],
        )
        connection.execute("DELETE FROM widgets WHERE id = 'w-a'")
    return runtime, database_path


def _second_revision(tmp_path: Path, upgrade: str) -> None:
    head = textwrap.dedent(
        """
        from alembic import op
        import sqlalchemy as sa

        revision = "0002_widget_names"
        down_revision = "0001_create_widgets"
        branch_labels = None
        depends_on = None

        def downgrade():
            pass

        def upgrade():
        """
    ).strip()
    body = textwrap.indent(textwrap.dedent(upgrade).strip(), "    ")
    _write_revision(tmp_path, "0002_widget_names", f"{head}\n{body}\n")


def test_an_orphan_from_before_the_upgrade_does_not_refuse_a_rebuild_of_its_table(
    tmp_path: Path,
) -> None:
    """A batch ``recreate="always"`` rebuild copies rows with ``INSERT ...
    SELECT``, which renumbers the implicit rowid of a table without an INTEGER
    PRIMARY KEY once earlier deletes left gaps. An orphan that was already
    there moves to a new rowid; it is still not the revision's doing."""

    runtime, database_path = _widgets_with_an_old_orphan(tmp_path)
    _second_revision(
        tmp_path,
        """
        with op.batch_alter_table("widgets", recreate="always") as batch:
            batch.add_column(sa.Column("name", sa.String(), nullable=True))
        """,
    )

    assert runtime.upgrade() == "0002_widget_names"
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT id, rack_id FROM widgets ORDER BY id").fetchall() == [
            ("w-b", 1),
            ("w-orphan", 42),
        ]


def test_a_new_orphan_is_refused_even_where_the_revision_removed_an_old_one(
    tmp_path: Path,
) -> None:
    """Old and new violations are told apart by the row, not by how many
    there are: removing one orphan does not pay for another."""

    runtime, database_path = _widgets_with_an_old_orphan(tmp_path)
    _second_revision(
        tmp_path,
        """
        bind = op.get_bind()
        bind.exec_driver_sql("DELETE FROM widgets WHERE id = 'w-orphan'")
        bind.exec_driver_sql("UPDATE widgets SET rack_id = 99 WHERE id = 'w-b'")
        """,
    )

    with pytest.raises(RuntimeError, match="1 new foreign-key violation"):
        runtime.upgrade()
    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("0001_create_widgets",)
        ]


def _old_orphans_then(
    tmp_path: Path, tables: str, rows: str, upgrade: str
) -> tuple[AlembicMigrationRuntime, Path]:
    """``0001`` creates ``tables`` (raw SQL); ``rows`` go in with enforcement
    off between the upgrades, so they are there before ``0002`` runs ``upgrade``."""

    runtime, database_path, _revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    statements = [one.strip() for one in tables.split(";") if one.strip()]
    _write_revision(
        tmp_path,
        "0001_create_widgets",
        f"""
        from alembic import op

        revision = "0001_create_widgets"
        down_revision = None
        branch_labels = None
        depends_on = None

        def upgrade():
            for statement in {statements!r}:
                op.get_bind().exec_driver_sql(statement)

        def downgrade():
            pass
        """,
    )
    assert runtime.upgrade() == "0001_create_widgets"
    with sqlite3.connect(database_path) as connection:
        connection.executescript(rows)
    _second_revision(tmp_path, upgrade)
    return runtime, database_path


@pytest.mark.parametrize(
    ("child", "definition"),
    [
        ("nopk", "CREATE TABLE nopk (name TEXT, p_id INTEGER REFERENCES p(id))"),
        (
            "wr",
            "CREATE TABLE wr (id TEXT PRIMARY KEY, p_id INTEGER REFERENCES p(id)) WITHOUT ROWID",
        ),
        ('we"ird', 'CREATE TABLE "we""ird" (id TEXT PRIMARY KEY, p_id INTEGER REFERENCES p(id))'),
    ],
    ids=["no-primary-key", "without-rowid", "quoted-name"],
)
def test_an_old_orphan_in_any_kind_of_table_lets_the_upgrade_commit(
    tmp_path: Path, child: str, definition: str
) -> None:
    quoted = '"' + child.replace('"', '""') + '"'
    runtime, _database_path = _old_orphans_then(
        tmp_path,
        f"CREATE TABLE p (id INTEGER PRIMARY KEY); {definition}",
        f"INSERT INTO {quoted} VALUES ('a', 42);",
        'op.create_table("unrelated", sa.Column("id", sa.Integer(), primary_key=True))',
    )

    assert runtime.upgrade() == "0002_widget_names"


def test_an_old_orphan_survives_a_rebuild_that_adds_a_foreign_key_before_its_own(
    tmp_path: Path,
) -> None:
    """SQLite numbers a table's foreign keys from the last declared: a
    rebuild that declares one after ``src`` moves ``src``'s fkid from 0 to 1.
    The old orphan's foreign key is named by its columns, which stay."""

    runtime, _database_path = _old_orphans_then(
        tmp_path,
        "CREATE TABLE accounts (id TEXT PRIMARY KEY);"
        "CREATE TABLE owners (id TEXT PRIMARY KEY);"
        "CREATE TABLE t (id TEXT PRIMARY KEY, src TEXT REFERENCES accounts(id), owner TEXT)",
        "INSERT INTO t VALUES ('t1', 'gone', NULL);",
        """
        bind = op.get_bind()
        bind.exec_driver_sql(
            "CREATE TABLE t_new (id TEXT PRIMARY KEY,"
            " src TEXT REFERENCES accounts(id), owner TEXT REFERENCES owners(id))"
        )
        bind.exec_driver_sql("INSERT INTO t_new SELECT id, src, owner FROM t")
        bind.exec_driver_sql("DROP TABLE t")
        bind.exec_driver_sql("ALTER TABLE t_new RENAME TO t")
        """,
    )

    assert runtime.upgrade() == "0002_widget_names"


def test_a_new_orphan_through_another_foreign_key_of_the_same_row_is_refused(
    tmp_path: Path,
) -> None:
    """One row, two references to the same parent: fixing the old orphan in
    one column does not pay for a new one in the other."""

    runtime, _database_path = _old_orphans_then(
        tmp_path,
        "CREATE TABLE accounts (id TEXT PRIMARY KEY);"
        "CREATE TABLE transfers (id TEXT PRIMARY KEY,"
        " src TEXT REFERENCES accounts(id), dst TEXT REFERENCES accounts(id))",
        "INSERT INTO accounts VALUES ('a'); INSERT INTO transfers VALUES ('t1', 'gone', 'a');",
        """
        op.get_bind().exec_driver_sql(
            "UPDATE transfers SET src = 'a', dst = 'gone2' WHERE id = 't1'"
        )
        """,
    )

    with pytest.raises(RuntimeError, match="1 new foreign-key violation"):
        runtime.upgrade()


def test_a_failed_sqlite_upgrade_with_foreign_keys_off_leaves_nothing(tmp_path: Path) -> None:
    runtime, database_path, _revision = _runtime(tmp_path, sqlite_foreign_keys=False)
    (tmp_path / "migrations" / "versions" / "0001_create_widgets.py").write_text(
        textwrap.dedent(
            """
            from alembic import op
            import sqlalchemy as sa

            revision = "0001_create_widgets"
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                op.create_table("widgets", sa.Column("id", sa.Integer(), primary_key=True))
                op.get_bind().exec_driver_sql("INSERT INTO widgets VALUES (1)")
                raise RuntimeError("revision failed")

            def downgrade():
                op.drop_table("widgets")
            """
        ).strip()
        + "\n"
    )

    with pytest.raises(RuntimeError, match="revision failed"):
        runtime.upgrade()

    with sqlite3.connect(database_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    assert "widgets" not in tables


def test_advisory_lock_id_is_stable_and_compatible_with_existing_apps() -> None:
    assert migration_advisory_lock_id("moneyinator3000") == -8346466147888688655
    digest = hashlib.sha256(b"moneyinator3000:alembic").digest()
    assert migration_advisory_lock_id("moneyinator3000") == int.from_bytes(
        digest[:8],
        "big",
        signed=True,
    )
    assert migration_advisory_lock_id("movieinator3000") != migration_advisory_lock_id(
        "moneyinator3000"
    )


@pytest.mark.parametrize("namespace", ["", " app", "app ", "app\nname"])
def test_runtime_rejects_unstable_app_namespaces(namespace: str) -> None:
    with pytest.raises(ValueError, match="app_namespace"):
        MigrationRuntimeConfig(
            app_namespace=namespace,
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
        )


def test_runtime_config_rejects_invalid_retry_and_lock_values() -> None:
    base: dict[str, Any] = {
        "app_namespace": "app",
        "database_url": "sqlite://",
        "alembic_ini_path": "alembic.ini",
    }
    with pytest.raises(ValueError, match="connect_attempts"):
        MigrationRuntimeConfig(**base, connect_attempts=0)
    with pytest.raises(ValueError, match="connect_interval_seconds"):
        MigrationRuntimeConfig(**base, connect_interval_seconds=-0.1)
    with pytest.raises(ValueError, match="advisory_lock_timeout_seconds"):
        MigrationRuntimeConfig(**base, advisory_lock_timeout_seconds=0)
    with pytest.raises(ValueError, match="statement_lock_timeout_seconds"):
        MigrationRuntimeConfig(**base, statement_lock_timeout_seconds=0)
    with pytest.raises(ValueError, match="connect_attempts"):
        MigrationRuntimeConfig(**base, connect_attempts=True)
    with pytest.raises(ValueError, match="connect_interval_seconds"):
        MigrationRuntimeConfig(**base, connect_interval_seconds=float("nan"))


def test_runtime_config_reads_strict_environment_tuning() -> None:
    config = MigrationRuntimeConfig.from_env(
        app_namespace="app",
        database_url="sqlite://",
        alembic_ini_path="alembic.ini",
        environ={
            "MIGRATION_CONNECT_ATTEMPTS": "7",
            "MIGRATION_CONNECT_INTERVAL_SECONDS": "0.5",
            "MIGRATION_LOCK_TIMEOUT_SECONDS": "45",
        },
    )

    assert config.connect_attempts == 7
    assert config.connect_interval_seconds == 0.5
    assert config.advisory_lock_timeout_seconds == 45
    # Unset gives each statement the ten-second default; "off" lets every
    # statement inherit the advisory-lock timeout.
    assert config.statement_lock_timeout_seconds == 10
    assert (
        MigrationRuntimeConfig.from_env(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            environ={"MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS": "off"},
        ).statement_lock_timeout_seconds
        is None
    )
    assert (
        MigrationRuntimeConfig.from_env(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            environ={"MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS": "5"},
        ).statement_lock_timeout_seconds
        == 5
    )
    with pytest.raises(RuntimeError, match="MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS"):
        MigrationRuntimeConfig.from_env(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            environ={"MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS": "0"},
        )

    with pytest.raises(RuntimeError, match="MIGRATION_CONNECT_ATTEMPTS"):
        MigrationRuntimeConfig.from_env(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            environ={"MIGRATION_CONNECT_ATTEMPTS": "0"},
        )
    with pytest.raises(RuntimeError, match="MIGRATION_CONNECT_INTERVAL_SECONDS"):
        MigrationRuntimeConfig.from_env(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            environ={"MIGRATION_CONNECT_INTERVAL_SECONDS": "nan"},
        )


def test_upgrade_and_at_head_preflight_use_app_validators(tmp_path: Path) -> None:
    head_calls: list[str] = []
    preflight_calls: list[MigrationPreflightContext] = []

    def assert_head_schema(connection: Connection, head: str) -> None:
        assert sa.inspect(connection).has_table("widgets")
        assert connection.scalar(sa.text("SELECT count(*) FROM widgets")) == 0
        head_calls.append(head)

    def validate_preflight(
        connection: Connection,
        context: MigrationPreflightContext,
    ) -> None:
        assert sa.inspect(connection).has_table("widgets")
        preflight_calls.append(context)

    runtime, _database_path, revision = _runtime(
        tmp_path,
        head_schema_validator=assert_head_schema,
        preflight_validator=validate_preflight,
    )

    assert runtime.head_revision() == revision
    assert runtime.upgrade() == revision
    result = runtime.preflight()

    assert result.current_revision == revision
    assert result.is_at_head
    assert result.summary() == f"Migration preflight: {revision} -> {revision}"
    assert head_calls == [revision, revision]
    assert preflight_calls == [result]


@pytest.mark.parametrize(
    "requirement", ["require_unicode_case_folding", "require_unicode_ctype"]
)
def test_the_locale_requirements_are_about_postgresql_only(
    tmp_path: Path, requirement: str
) -> None:
    # SQLite's lower() is ASCII-only by design and is what test suites run
    # on: an application that sets a requirement still migrates there.
    ini_path, revision = _write_alembic_project(tmp_path)
    runtime = AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="testinator3000",
            database_url=f"sqlite+aiosqlite:///{tmp_path / 'database.sqlite3'}",
            alembic_ini_path=ini_path,
        ),
        **{requirement: True},
    )

    assert runtime.upgrade() == revision
    assert runtime.preflight().is_at_head


def test_empty_database_preflight_is_allowed_and_read_only(tmp_path: Path) -> None:
    runtime, _database_path, revision = _runtime(tmp_path)

    result = runtime.preflight()

    assert result == MigrationPreflightContext(
        head_revision=revision,
        current_revision=None,
        table_names=frozenset(),
    )
    assert result.is_empty
    assert result.summary() == "Migration preflight: empty database"


def test_unstamped_nonempty_database_needs_an_explicit_opt_in_and_validator(tmp_path: Path) -> None:
    runtime, _database_path, revision = _runtime(tmp_path)
    engine = sa.create_engine(runtime.sync_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE legacy (id INTEGER PRIMARY KEY)"))
    finally:
        engine.dispose()

    with pytest.raises(RuntimeError, match="missing the Alembic revision table"):
        runtime.preflight()

    accepted: list[MigrationPreflightContext] = []

    def validate_legacy(
        connection: Connection,
        context: MigrationPreflightContext,
    ) -> None:
        assert sa.inspect(connection).has_table("legacy")
        assert context.is_unstamped
        accepted.append(context)

    validated_runtime = AlembicMigrationRuntime(
        runtime.config,
        preflight_validator=validate_legacy,
        allow_unstamped_database=True,
    )
    result = validated_runtime.preflight()

    assert result.head_revision == revision
    assert result.current_revision is None
    assert result.table_names == frozenset({"legacy"})
    assert result.summary() == "Migration preflight: unstamped database accepted"
    assert accepted == [result]


def test_a_validator_alone_does_not_admit_an_unstamped_database(
    tmp_path: Path,
) -> None:
    # An application validator used to replace the kit's refusal: one that
    # checked only its own rules let a non-empty unstamped database through.
    runtime, _database_path, _revision = _runtime(tmp_path)
    engine = sa.create_engine(runtime.sync_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE TABLE legacy (id INTEGER PRIMARY KEY)"))
    finally:
        engine.dispose()
    validated: list[MigrationPreflightContext] = []

    def validate_domain_rules(
        connection: Connection,
        context: MigrationPreflightContext,
    ) -> None:
        validated.append(context)

    with_validator = AlembicMigrationRuntime(
        runtime.config,
        preflight_validator=validate_domain_rules,
    )

    with pytest.raises(RuntimeError, match="missing the Alembic revision table"):
        with_validator.preflight()
    assert validated == []
    with pytest.raises(ValueError, match="needs a preflight_validator"):
        AlembicMigrationRuntime(runtime.config, allow_unstamped_database=True)


def test_preflight_rejects_unknown_revision(tmp_path: Path) -> None:
    runtime, _database_path, _revision = _runtime(tmp_path)
    runtime.upgrade()
    engine = sa.create_engine(runtime.sync_database_url)
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text("UPDATE alembic_version SET version_num = 'unknown_revision'")
            )
    finally:
        engine.dispose()

    with pytest.raises(RuntimeError, match="Unknown deployed Alembic revision"):
        runtime.preflight()


def test_sqlite_preflight_blocks_app_callback_writes(tmp_path: Path) -> None:
    runtime, _database_path, _revision = _runtime(tmp_path)
    runtime.upgrade()

    def attempt_write(
        connection: Connection,
        _context: MigrationPreflightContext,
    ) -> None:
        connection.execute(
            sa.text("INSERT INTO widgets (id, name) VALUES (1, 'forbidden')")
        )

    read_only_runtime = AlembicMigrationRuntime(
        runtime.config,
        preflight_validator=attempt_write,
    )
    with pytest.raises(OperationalError, match="readonly"):
        read_only_runtime.preflight()

    engine = sa.create_engine(runtime.sync_database_url)
    try:
        with engine.connect() as connection:
            assert connection.scalar(sa.text("SELECT count(*) FROM widgets")) == 0
    finally:
        engine.dispose()


class _FakeConnection:
    def execute(self, _statement: object) -> None:
        return None


class _FakeConnectionContext:
    def __init__(self, engine: "_FakeEngine") -> None:
        self.engine = engine

    def __enter__(self) -> _FakeConnection:
        self.engine.attempts += 1
        if self.engine.attempts <= self.engine.failures:
            raise OperationalError("SELECT 1", {}, RuntimeError("offline"))
        return _FakeConnection()

    def __exit__(self, *_args: object) -> None:
        return None


class _FakeEngine:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.attempts = 0
        self.disposed = False

    def connect(self) -> _FakeConnectionContext:
        return _FakeConnectionContext(self)

    def dispose(self) -> None:
        self.disposed = True


def test_wait_for_database_retries_operational_connectivity_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="app",
            database_url="sqlite://",
            alembic_ini_path="alembic.ini",
            connect_attempts=3,
            connect_interval_seconds=0.25,
        )
    )
    engine = _FakeEngine(failures=2)
    monkeypatch.setattr(migration_module.sa, "create_engine", lambda *_a, **_k: engine)
    retries: list[tuple[int, int, float]] = []
    sleeps: list[float] = []

    runtime.wait_for_database(
        on_retry=lambda attempt, attempts, interval: retries.append(
            (attempt, attempts, interval)
        ),
        sleep=sleeps.append,
    )

    assert engine.attempts == 3
    assert engine.disposed
    assert retries == [(1, 3, 0.25), (2, 3, 0.25)]
    assert sleeps == [0.25, 0.25]


class _RecordingPostgresConnection:
    dialect = SimpleNamespace(name="postgresql")

    def __init__(self) -> None:
        self.driver_sql: list[str] = []
        self.executions: list[tuple[str, object]] = []

    def exec_driver_sql(self, statement: str) -> None:
        self.driver_sql.append(statement)

    def execute(self, statement: object, parameters: object = None) -> None:
        self.executions.append((str(statement), parameters))


def test_postgresql_lock_and_preflight_are_transaction_scoped() -> None:
    runtime = AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="moneyinator3000",
            database_url="postgresql+asyncpg://database/app",
            alembic_ini_path="alembic.ini",
            advisory_lock_timeout_seconds=45,
        )
    )
    connection = _RecordingPostgresConnection()

    runtime._acquire_migration_lock(connection)  # type: ignore[arg-type]
    runtime._make_transaction_read_only(connection)  # type: ignore[arg-type]

    # The default statement limit is transaction-scoped too.
    assert connection.driver_sql == [
        "SET LOCAL lock_timeout = '45s'",
        "SET LOCAL lock_timeout = '10s'",
        "SET TRANSACTION READ ONLY",
    ]
    assert connection.executions == [
        (
            "SELECT pg_advisory_xact_lock(:lock_id)",
            {"lock_id": -8346466147888688655},
        )
    ]


class _StubRuntime:
    def __init__(
        self,
        *,
        preflight: MigrationPreflightContext | None = None,
        upgrade_error: Exception | None = None,
    ) -> None:
        self.preflight_result = preflight
        self.upgrade_error = upgrade_error
        self.wait_calls = 0
        self.upgrade_calls = 0
        self.preflight_calls = 0

    def wait_for_database(self, **_kwargs: object) -> None:
        self.wait_calls += 1

    def upgrade(self) -> str:
        self.upgrade_calls += 1
        if self.upgrade_error is not None:
            raise self.upgrade_error
        return "head"

    def preflight(self) -> MigrationPreflightContext:
        self.preflight_calls += 1
        assert self.preflight_result is not None
        return self.preflight_result


def test_entrypoint_preserves_pull_up_auto_migration_by_default() -> None:
    runtime = _StubRuntime()
    starts: list[tuple[str, int]] = []
    logs: list[str] = []

    operation = run_migration_entrypoint(
        runtime,  # type: ignore[arg-type]
        start_application=lambda host, port: starts.append((host, port)),
        argv=["--host", "127.0.0.1", "--port", "9000"],
        environ={},
        log=logs.append,
    )

    assert operation is MigrationOperation.START_APPLICATION
    assert runtime.wait_calls == 1
    assert runtime.upgrade_calls == 1
    assert starts == [("127.0.0.1", 9000)]
    assert "Running startup database migration..." in logs


def test_entrypoint_managed_mode_skips_startup_migration() -> None:
    runtime = _StubRuntime()
    starts: list[tuple[str, int]] = []

    operation = run_migration_entrypoint(
        runtime,  # type: ignore[arg-type]
        start_application=lambda host, port: starts.append((host, port)),
        argv=[],
        environ={"AUTO_MIGRATE": "false"},
        log=lambda _message: None,
    )

    assert operation is MigrationOperation.START_APPLICATION
    assert runtime.wait_calls == 0
    assert runtime.upgrade_calls == 0
    assert starts == [("0.0.0.0", 8000)]


def test_entrypoint_one_shot_and_preflight_do_not_start_application() -> None:
    preflight = MigrationPreflightContext(
        head_revision="head",
        current_revision="previous",
        table_names=frozenset({"alembic_version", "widgets"}),
    )
    runtime = _StubRuntime(preflight=preflight)
    starts: list[tuple[str, int]] = []
    logs: list[str] = []

    migration_operation = run_migration_entrypoint(
        runtime,  # type: ignore[arg-type]
        start_application=lambda host, port: starts.append((host, port)),
        argv=["--migrate-only"],
        log=logs.append,
    )
    preflight_operation = run_migration_entrypoint(
        runtime,  # type: ignore[arg-type]
        start_application=lambda host, port: starts.append((host, port)),
        argv=["--migration-preflight"],
        log=logs.append,
    )

    assert migration_operation is MigrationOperation.MIGRATE_ONLY
    assert preflight_operation is MigrationOperation.PREFLIGHT
    assert runtime.wait_calls == 2
    assert runtime.upgrade_calls == 1
    assert runtime.preflight_calls == 1
    assert starts == []
    assert preflight.summary() in logs


def test_entrypoint_never_retries_failed_migration() -> None:
    runtime = _StubRuntime(upgrade_error=RuntimeError("broken migration"))
    with pytest.raises(RuntimeError, match="broken migration"):
        run_migration_entrypoint(
            runtime,  # type: ignore[arg-type]
            start_application=lambda _host, _port: pytest.fail("must not start"),
            argv=[],
            environ={},
            log=lambda _message: None,
        )

    assert runtime.wait_calls == 1
    assert runtime.upgrade_calls == 1


async def _readiness_after(
    runtime: AlembicMigrationRuntime, database_path: Path, statement: str | None
) -> object:
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    check = runtime.schema_at_head_readiness_check()
    engine = create_async_engine(f"sqlite+aiosqlite:///{database_path}")
    try:
        if statement is not None:
            async with engine.begin() as connection:
                await connection.execute(sa.text(statement))
        async with AsyncSession(engine) as session:
            return await check(session)
    finally:
        await engine.dispose()


def test_schema_at_head_readiness_passes_only_at_the_images_head(
    tmp_path: Path,
) -> None:
    # A restore from backup, a manual downgrade or another release migrating
    # under a running app leaves it serving a schema it was not built for;
    # /api/ready must stop sending it traffic instead of answering 200.
    import asyncio

    from inator_backend_kit import NotReady

    runtime, database_path, _revision = _runtime(tmp_path)
    runtime.upgrade()

    assert asyncio.run(_readiness_after(runtime, database_path, None)) is None

    for statement in (
        "UPDATE alembic_version SET version_num = '0000_older'",
        "DELETE FROM alembic_version",
    ):
        outcome = asyncio.run(_readiness_after(runtime, database_path, statement))
        assert isinstance(outcome, NotReady), statement
        assert outcome.reason.startswith("schema_not_at_head:")
