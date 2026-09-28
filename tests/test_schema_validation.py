from __future__ import annotations

import pytest
import sqlalchemy as sa

from inator_backend_kit import MetadataSchemaContract, PostgresTriggerDefinition
from inator_backend_kit.schema_validation import (
    _assert_check_constraint_contract,
    _normalize_sql,
    _type_signature,
)
from sqlalchemy.dialects import postgresql


def _contract_fixture() -> tuple[sa.Engine, sa.MetaData, MetadataSchemaContract]:
    metadata = sa.MetaData()
    parents = sa.Table(
        "parents",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "name",
            sa.String(64),
            nullable=False,
            server_default=sa.text("'unknown'"),
        ),
        sa.UniqueConstraint("name", name="uq_parents_name"),
    )
    sa.Table(
        "children",
        metadata,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "parent_id",
            sa.Integer(),
            sa.ForeignKey(
                parents.c.id,
                name="fk_children_parent",
                ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column("score", sa.Integer(), nullable=False),
        sa.CheckConstraint("score >= 0", name="ck_children_score"),
        sa.Index("ix_children_parent_score", "parent_id", "score"),
    )
    engine = sa.create_engine("sqlite:///:memory:")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE alembic_version "
            "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
        )
        connection.execute(
            sa.text("INSERT INTO alembic_version(version_num) VALUES ('head1')")
        )
    return engine, metadata, MetadataSchemaContract.build(metadata)


def test_metadata_schema_contract_accepts_matching_head() -> None:
    engine, _metadata, contract = _contract_fixture()
    try:
        with engine.connect() as connection:
            contract(connection, "head1")
    finally:
        engine.dispose()


def test_postgresql_current_timestamp_matches_now_default() -> None:
    assert _normalize_sql("CURRENT_TIMESTAMP") == _normalize_sql("now()")


def test_postgresql_jsonb_literal_matches_unquoted_json_default() -> None:
    assert _normalize_sql("'[]'::jsonb") == _normalize_sql("[]")


def test_postgresql_quoted_text_literal_matches_runtime_default() -> None:
    assert _normalize_sql("'static'::character varying") == _normalize_sql("static")


def test_postgresql_float_matches_reflected_double_precision() -> None:
    dialect = postgresql.dialect()
    assert _type_signature(sa.Float(), dialect) == _type_signature(
        postgresql.DOUBLE_PRECISION(), dialect
    )


def test_metadata_schema_contract_rejects_revision_mismatch() -> None:
    engine, _metadata, contract = _contract_fixture()
    try:
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="Expected Alembic head head2"):
                contract(connection, "head2")
    finally:
        engine.dispose()


def test_metadata_schema_contract_rejects_unexpected_table() -> None:
    engine, _metadata, contract = _contract_fixture()
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE drift (id INTEGER PRIMARY KEY)")
        with engine.connect() as connection:
            with pytest.raises(RuntimeError, match="unexpected tables.*drift"):
                contract(connection, "head1")
    finally:
        engine.dispose()


def test_metadata_schema_contract_rejects_changed_check_expression() -> None:
    engine, metadata, _contract = _contract_fixture()
    children_check = next(
        constraint
        for constraint in metadata.tables["children"].constraints
        if isinstance(constraint, sa.CheckConstraint)
    )
    children_check.sqltext = sa.text("score > 0")
    contract = MetadataSchemaContract.build(metadata)

    try:
        with engine.connect() as connection:
            with pytest.raises(
                RuntimeError,
                match="check constraints differ",
            ):
                contract(connection, "head1")
    finally:
        engine.dispose()


def test_postgresql_check_contract_accepts_server_deparsed_expression() -> None:
    _assert_check_constraint_contract(
        table_name="users",
        dialect_name="postgresql",
        actual={
            "ck_users_username_path_safe": (
                "char_length(username) >= 2 AND char_length(username) <= 64 "
                "AND username ~ '^[a-z0-9]+$'"
            ),
            "ck_users_status": "status = ANY (ARRAY['active', 'disabled'])",
        },
        expected={
            "ck_users_username_path_safe": (
                "char_length(username) BETWEEN 2 AND 64 AND username ~ '^[a-z0-9]+$'"
            ),
            "ck_users_status": "status IN ('active', 'disabled')",
        },
    )


def test_postgresql_check_contract_rejects_named_constraint_drift() -> None:
    with pytest.raises(
        RuntimeError,
        match=r"expected \['ck_users_username_path_safe'\], found \['wrong'\]",
    ):
        _assert_check_constraint_contract(
            table_name="users",
            dialect_name="postgresql",
            actual={"wrong": "true"},
            expected={"ck_users_username_path_safe": "true"},
        )


def test_metadata_schema_contract_copies_extension_inputs() -> None:
    metadata = sa.MetaData()
    allowed = ["alembic_version", "external_data"]
    triggers = [("events", "tr_events_guard")]

    contract = MetadataSchemaContract.build(
        metadata,
        allowed_extra_tables=allowed,
        required_postgresql_triggers=triggers,
    )
    allowed.append("late")
    triggers.append(("events", "late"))

    assert contract.allowed_extra_tables == frozenset(
        {"alembic_version", "external_data"}
    )
    assert contract.required_postgresql_triggers == frozenset(
        {("events", "tr_events_guard")}
    )


def test_metadata_schema_contract_splits_a_trigger_map_into_presence_and_definition() -> (
    None
):
    guards = {
        ("proxies", "trg_proxies_workspace_immutable"): ("BEFORE UPDATE", "f()"),
        ("proxies", "trg_proxies_audit"): None,
    }

    contract = MetadataSchemaContract.build(
        sa.MetaData(), required_postgresql_triggers=guards
    )
    guards[("proxies", "late")] = ("BEFORE INSERT", "g()")

    assert contract.required_postgresql_triggers == frozenset(
        {
            ("proxies", "trg_proxies_workspace_immutable"),
            ("proxies", "trg_proxies_audit"),
        }
    )
    assert dict(contract.postgresql_trigger_definitions) == {
        ("proxies", "trg_proxies_workspace_immutable"): PostgresTriggerDefinition(
            "BEFORE UPDATE", "f()"
        )
    }
