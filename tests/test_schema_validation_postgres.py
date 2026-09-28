"""PostgreSQL proof that required triggers must exist, fire and do their job.

``MetadataSchemaContract`` reads triggers from ``pg_trigger``, so only a real
server can show that a disabled trigger, one on the wrong event and one that
calls another function are each rejected, and that a correct one passes. The
tests are skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
PostgreSQL URL whose role may CREATE DATABASE; they connect through the
locked psycopg2 driver. For example::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_schema_validation_postgres.py

Each test works in a scratch database that it creates and drops. In CI the
``postgres-release-gate`` job sets the URL and fails if a test is skipped.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from inator_backend_kit import MetadataSchemaContract, workspace_guard_triggers

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
HEAD = "head0001"

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)

metadata = sa.MetaData()
sa.Table(
    "workspaces",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
)
sa.Table(
    "servers",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column(
        "workspace_id",
        sa.Integer,
        sa.ForeignKey("workspaces.id", name="fk_servers_workspace"),
        nullable=False,
    ),
)
sa.Table(
    "credentials",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True, autoincrement=False),
    sa.Column(
        "workspace_id",
        sa.Integer,
        sa.ForeignKey("workspaces.id", name="fk_credentials_workspace"),
        nullable=False,
    ),
    sa.Column(
        "server_id",
        sa.Integer,
        sa.ForeignKey("servers.id", name="fk_credentials_server"),
        nullable=False,
    ),
)

GUARDS = workspace_guard_triggers(
    metadata,
    immutable_call="app_reject_workspace_move()",
    reference_call="app_guard_workspace_reference('{column}', '{target}')",
)
CONTRACT = MetadataSchemaContract.build(
    metadata,
    required_postgresql_triggers=GUARDS,
)

SCHEMA_SQL = """
CREATE FUNCTION app_reject_workspace_move() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'workspace_id is immutable';
END $$;

CREATE FUNCTION app_guard_workspace_reference() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RETURN NEW;
END $$;

CREATE FUNCTION app_other_function() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RETURN NEW;
END $$;

CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY);
INSERT INTO alembic_version VALUES ('head0001');

CREATE TRIGGER trg_servers_workspace_immutable
    BEFORE UPDATE OF workspace_id ON public.servers
    FOR EACH ROW EXECUTE FUNCTION public.app_reject_workspace_move();
CREATE TRIGGER trg_credentials_workspace_immutable
    BEFORE UPDATE OF workspace_id ON public.credentials
    FOR EACH ROW EXECUTE FUNCTION public.app_reject_workspace_move();
CREATE TRIGGER trg_credentials_server_id_workspace
    BEFORE INSERT OR UPDATE OF server_id, workspace_id ON public.credentials
    FOR EACH ROW EXECUTE FUNCTION
    public.app_guard_workspace_reference('server_id', 'servers');
"""


@pytest.fixture
def engine() -> Iterator[Engine]:
    server_url = sa.make_url(POSTGRES_URL).set(drivername="postgresql+psycopg2")
    server = sa.create_engine(server_url, isolation_level="AUTOCOMMIT")
    name = f"schema_triggers_{secrets.token_hex(6)}"
    try:
        with server.connect() as connection:
            connection.execute(sa.text(f'CREATE DATABASE "{name}"'))
        database = sa.create_engine(server_url.set(database=name))
        try:
            with database.begin() as connection:
                metadata.create_all(connection)
                connection.exec_driver_sql(SCHEMA_SQL)
            yield database
        finally:
            database.dispose()
            with server.connect() as connection:
                connection.execute(
                    sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
    finally:
        server.dispose()


def _validate(engine: Engine, change: str = "") -> None:
    with engine.begin() as connection:
        if change:
            connection.exec_driver_sql(change)
        CONTRACT(connection, HEAD)


def test_enabled_triggers_with_the_expected_event_and_call_pass(
    engine: Engine,
) -> None:
    _validate(engine)


def test_a_trigger_enabled_always_still_fires_and_passes(engine: Engine) -> None:
    _validate(
        engine,
        "ALTER TABLE servers ENABLE ALWAYS TRIGGER trg_servers_workspace_immutable",
    )


def test_a_disabled_trigger_is_rejected_as_disabled(engine: Engine) -> None:
    with pytest.raises(
        RuntimeError,
        match=r"disabled: \[\('servers', 'trg_servers_workspace_immutable'\)\]",
    ):
        _validate(
            engine,
            "ALTER TABLE servers DISABLE TRIGGER trg_servers_workspace_immutable",
        )


def test_a_replica_only_trigger_is_rejected_as_disabled(engine: Engine) -> None:
    # A replica-only trigger never fires in the application's own sessions.
    with pytest.raises(
        RuntimeError,
        match=r"disabled: \[\('servers', 'trg_servers_workspace_immutable'\)\]",
    ):
        _validate(
            engine,
            "ALTER TABLE servers ENABLE REPLICA TRIGGER trg_servers_workspace_immutable",
        )


def test_a_disabled_trigger_without_a_definition_is_rejected(engine: Engine) -> None:
    contract = MetadataSchemaContract.build(
        metadata,
        required_postgresql_triggers=[("servers", "trg_servers_workspace_immutable")],
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "ALTER TABLE servers DISABLE TRIGGER trg_servers_workspace_immutable"
        )
        with pytest.raises(RuntimeError, match=r"disabled: "):
            contract(connection, HEAD)


def test_a_trigger_on_the_wrong_event_is_rejected(engine: Engine) -> None:
    # Guarding only UPDATE lets an INSERT reference another workspace's row.
    change = """
        DROP TRIGGER trg_credentials_server_id_workspace ON credentials;
        CREATE TRIGGER trg_credentials_server_id_workspace
            BEFORE UPDATE OF server_id, workspace_id ON credentials
            FOR EACH ROW EXECUTE FUNCTION
            app_guard_workspace_reference('server_id', 'servers');
    """
    with pytest.raises(RuntimeError) as raised:
        _validate(engine, change)
    message = str(raised.value)
    assert (
        "wrong event (table, trigger, expected, found): [('credentials', "
        "'trg_credentials_server_id_workspace', "
        "'BEFORE INSERT OR UPDATE OF server_id, workspace_id', "
        "'BEFORE UPDATE OF server_id, workspace_id')]"
    ) in message
    assert "wrong function" not in message
    assert "disabled" not in message


def test_a_trigger_calling_another_function_is_rejected(engine: Engine) -> None:
    change = """
        DROP TRIGGER trg_servers_workspace_immutable ON servers;
        CREATE TRIGGER trg_servers_workspace_immutable
            BEFORE UPDATE OF workspace_id ON servers
            FOR EACH ROW EXECUTE FUNCTION app_other_function();
    """
    with pytest.raises(RuntimeError) as raised:
        _validate(engine, change)
    message = str(raised.value)
    assert (
        "wrong function (table, trigger, expected, found): [('servers', "
        "'trg_servers_workspace_immutable', 'app_reject_workspace_move()', "
        "'app_other_function()')]"
    ) in message
    assert "wrong event" not in message


def test_a_reference_guard_with_the_wrong_arguments_is_rejected(
    engine: Engine,
) -> None:
    change = """
        DROP TRIGGER trg_credentials_server_id_workspace ON credentials;
        CREATE TRIGGER trg_credentials_server_id_workspace
            BEFORE INSERT OR UPDATE OF server_id, workspace_id ON credentials
            FOR EACH ROW EXECUTE FUNCTION
            app_guard_workspace_reference('server_id', 'workspaces');
    """
    with pytest.raises(RuntimeError) as raised:
        _validate(engine, change)
    assert (
        "wrong function (table, trigger, expected, found): [('credentials', "
        "'trg_credentials_server_id_workspace', "
        "\"app_guard_workspace_reference('server_id', 'servers')\", "
        "\"app_guard_workspace_reference('server_id', 'workspaces')\")]"
    ) in str(raised.value)


def test_a_missing_trigger_is_rejected_as_missing(engine: Engine) -> None:
    with pytest.raises(
        RuntimeError,
        match=r"missing: \[\('credentials', 'trg_credentials_workspace_immutable'\)\]",
    ):
        _validate(
            engine,
            "DROP TRIGGER trg_credentials_workspace_immutable ON credentials",
        )


def test_a_statement_level_guard_is_rejected(engine: Engine) -> None:
    # NEW and OLD are NULL in a statement-level trigger, so the guard is inert.
    change = """
        DROP TRIGGER trg_servers_workspace_immutable ON servers;
        CREATE TRIGGER trg_servers_workspace_immutable
            BEFORE UPDATE OF workspace_id ON servers
            FOR EACH STATEMENT EXECUTE FUNCTION app_reject_workspace_move();
    """
    with pytest.raises(RuntimeError) as raised:
        _validate(engine, change)
    message = str(raised.value)
    assert (
        "wrong level or condition (table, trigger, expected, found): [('servers', "
        "'trg_servers_workspace_immutable', 'FOR EACH ROW', 'FOR EACH STATEMENT')]"
    ) in message
    assert "wrong event" not in message
    assert "wrong function" not in message


def test_a_guard_with_a_condition_that_never_holds_is_rejected(
    engine: Engine,
) -> None:
    change = """
        DROP TRIGGER trg_credentials_server_id_workspace ON credentials;
        CREATE TRIGGER trg_credentials_server_id_workspace
            BEFORE INSERT OR UPDATE OF server_id, workspace_id ON credentials
            FOR EACH ROW WHEN (false) EXECUTE FUNCTION
            app_guard_workspace_reference('server_id', 'servers');
    """
    with pytest.raises(RuntimeError) as raised:
        _validate(engine, change)
    assert (
        "wrong level or condition (table, trigger, expected, found): "
        "[('credentials', 'trg_credentials_server_id_workspace', "
        "'FOR EACH ROW', 'FOR EACH ROW WHEN (false)')]"
    ) in str(raised.value)


def test_a_declared_statement_level_trigger_passes(engine: Engine) -> None:
    contract = MetadataSchemaContract.build(
        metadata,
        required_postgresql_triggers={
            ("servers", "trg_servers_audit"): (
                "AFTER INSERT",
                "app_other_function()",
                "FOR EACH STATEMENT",
            )
        },
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER trg_servers_audit AFTER INSERT ON servers "
            "FOR EACH STATEMENT EXECUTE FUNCTION app_other_function()"
        )
        contract(connection, HEAD)
