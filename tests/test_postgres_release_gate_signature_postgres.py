"""The release gate's schema signature tells apart what changes behaviour.

``SameSchemaAs`` and the "a failed migration left nothing" check compare
two databases' signatures. They compared equal while one database had a
guard trigger left disabled, a unique index a failed ``CREATE INDEX
CONCURRENTLY`` left INVALID (uniqueness not enforced), row-level security
and its policy, a table in another schema, privileges of the application
role, a domain's CHECK, a materialized view's query, a partition's bounds,
or an UNLOGGED table. Runs against the release server named by
``INATOR_KIT_RELEASE_GATE_DATABASE_URL``, like the gate's own tests.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from inator_backend_kit.postgres_release_gate import (
    PostgresReleaseGate,
    ReleaseGateError,
    release_gate_harness,
)

DATABASE_URL = os.environ.get("INATOR_KIT_RELEASE_GATE_DATABASE_URL")
pytestmark = pytest.mark.skipif(
    not DATABASE_URL,
    reason="INATOR_KIT_RELEASE_GATE_DATABASE_URL names no PostgreSQL release server",
)
psycopg2 = pytest.importorskip("psycopg2") if DATABASE_URL else None

ROLE = "inator_signature_app"
BASE = """
CREATE TABLE things (id int PRIMARY KEY, workspace_id int NOT NULL, name text NOT NULL,
                     serial text);
CREATE TABLE audit_log (id bigserial PRIMARY KEY, what text NOT NULL);
CREATE FUNCTION audit_is_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'audit_log is append-only'; END $$;
CREATE TRIGGER audit_guard BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_is_append_only();
"""
AUTOCOMMIT = "--autocommit--"

# (statements on one database, statements on the other)
DIFFERENT = {
    "a column only one path adds": ("", "ALTER TABLE things ADD COLUMN extra text"),
    "a trigger left disabled": ("", "ALTER TABLE audit_log DISABLE TRIGGER audit_guard"),
    "a unique index left INVALID": (
        "CREATE UNIQUE INDEX uq_things_serial ON things (serial)",
        "INSERT INTO things VALUES (1, 1, 'a', 'dup'), (2, 1, 'b', 'dup');"
        f"{AUTOCOMMIT}CREATE UNIQUE INDEX CONCURRENTLY uq_things_serial ON things (serial);"
        f"{AUTOCOMMIT}DELETE FROM things",
    ),
    "row-level security and a policy": (
        "ALTER TABLE things ENABLE ROW LEVEL SECURITY;"
        "CREATE POLICY ws ON things USING (workspace_id = 1)",
        "",
    ),
    "a table in another schema": (
        "CREATE SCHEMA archive; CREATE TABLE archive.old_things (id int)",
        "",
    ),
    "privileges of the application role": (
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON things TO {ROLE}",
        "",
    ),
    "a domain's CHECK": (
        "CREATE DOMAIN money_cents AS bigint CHECK (VALUE >= 0)",
        "CREATE DOMAIN money_cents AS bigint",
    ),
    "a materialized view's query": (
        "CREATE MATERIALIZED VIEW thing_names AS SELECT name FROM things WHERE workspace_id = 1",
        "CREATE MATERIALIZED VIEW thing_names AS SELECT name FROM things",
    ),
    "a partition's bounds": (
        "CREATE TABLE events (d date) PARTITION BY RANGE (d);"
        "CREATE TABLE events_2026 PARTITION OF events "
        "FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
        "CREATE TABLE events (d date) PARTITION BY RANGE (d);"
        "CREATE TABLE events_2026 PARTITION OF events "
        "FOR VALUES FROM ('2026-01-01') TO ('2026-07-01')",
    ),
    "an UNLOGGED table": ("CREATE TABLE jobs (id int)", "CREATE UNLOGGED TABLE jobs (id int)"),
}


@pytest.fixture(scope="module")
def gate(tmp_path_factory: pytest.TempPathFactory) -> PostgresReleaseGate:
    assert DATABASE_URL is not None and psycopg2 is not None
    root: Path = tmp_path_factory.mktemp("signature")
    (root / "alembic.ini").write_text("[alembic]\nscript_location = %(here)s/migrations\n")
    harness = release_gate_harness(
        backend_root=root,
        namespace="signature",
        purposes=("left", "right"),
        connection_factory=psycopg2.connect,
        environ={**os.environ, "DATABASE_URL": DATABASE_URL},
    )
    admin = psycopg2.connect(harness.admin_dsn())
    admin.autocommit = True
    with admin.cursor() as cursor:
        cursor.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = "
            f"'{ROLE}') THEN CREATE ROLE {ROLE}; END IF; END $$"
        )
    admin.close()
    return PostgresReleaseGate(harness, report=lambda _line: None)


def _run(gate: PostgresReleaseGate, database: str, sql: str) -> None:
    assert psycopg2 is not None
    connection = psycopg2.connect(gate.harness.dsn(database))
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            for part in sql.split(AUTOCOMMIT):
                if not part.strip():
                    continue
                try:
                    cursor.execute(part)
                except psycopg2.Error:
                    # The CONCURRENTLY build is meant to fail on the duplicate.
                    assert "CONCURRENTLY" in part
    finally:
        connection.close()


def _compare(gate: PostgresReleaseGate, left_sql: str, right_sql: str) -> None:
    with gate.harness.temporary_databases(["left", "right"]) as databases:
        for purpose, extra in (("left", left_sql), ("right", right_sql)):
            _run(gate, databases[purpose], BASE)
            _run(gate, databases[purpose], extra)
        gate.assert_same_schema(databases["right"], databases["left"])


def test_two_databases_made_the_same_way_have_the_same_signature(
    gate: PostgresReleaseGate,
) -> None:
    _compare(gate, "", "")


@pytest.mark.parametrize("name", sorted(DIFFERENT))
def test_a_difference_that_changes_behaviour_is_seen(
    gate: PostgresReleaseGate, name: str
) -> None:
    left, right = DIFFERENT[name]
    with pytest.raises(ReleaseGateError, match="differ"):
        _compare(gate, left, right)
