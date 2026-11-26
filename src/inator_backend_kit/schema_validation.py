"""Reusable runtime-to-database schema contract validation.

Applications still own their SQLAlchemy metadata and domain-specific database
objects.  This module owns the mechanical reflection comparison that was
previously duplicated in individual release entrypoints.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import re
from types import MappingProxyType
from typing import Any, NamedTuple

import sqlalchemy as sa
from sqlalchemy.engine import Connection

from .models import SQLITE_NOW_SQL


_SQL_WHITESPACE = re.compile(r"\s+")
_POSTGRES_CAST = re.compile(
    r"::(?:character varying|timestamp(?: with(?:out)? time zone)?|"
    r"double precision|boolean|bigint|integer|numeric|text|uuid|jsonb?)(?:\([^)]*\))?",
    re.IGNORECASE,
)
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _lower_outside_literals(text: str) -> str:
    """Lower-case SQL keywords and names, never a quoted literal's text.

    ``'Active'`` and ``'ACTIVE'`` are different defaults.
    """

    parts: list[str] = []
    position = 0
    for match in _SQL_LITERAL.finditer(text):
        parts.append(text[position : match.start()].lower())
        parts.append(match.group(0))
        position = match.end()
    parts.append(text[position:].lower())
    return "".join(parts)


_SEQUENCE_DEFAULT = re.compile(r"^nextval\('[^']+'(?:::regclass)?\)$")


# The kit's timestamp default on SQLite (``models.timestamp_now``) is ``now()``
# like ``CURRENT_TIMESTAMP``, whichever of the two a database was made with.
_SQLITE_NOW = _lower_outside_literals(_SQL_WHITESPACE.sub(" ", SQLITE_NOW_SQL))


def _normalize_sql(value: object | None) -> str | None:
    if value is None:
        return None
    normalized = _lower_outside_literals(_SQL_WHITESPACE.sub(" ", str(value).strip()))
    normalized = _POSTGRES_CAST.sub("", normalized)
    while normalized.startswith("(") and normalized.endswith(")"):
        depth = 0
        wraps_entire_expression = True
        for index, character in enumerate(normalized):
            if character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0 and index != len(normalized) - 1:
                    wraps_entire_expression = False
                    break
        if not wraps_entire_expression or depth != 0:
            break
        normalized = normalized[1:-1].strip()
    if normalized in ("current_timestamp", _SQLITE_NOW):
        return "now()"
    if len(normalized) >= 2 and normalized.startswith("'") and normalized.endswith("'"):
        return normalized[1:-1].replace("''", "'")
    return normalized


def _type_signature(
    type_: sa.types.TypeEngine[Any],
    dialect: sa.Dialect,
) -> str:
    compiled = str(type_.compile(dialect=dialect)).lower()
    compiled = compiled.replace("character varying", "varchar")
    compiled = compiled.replace("timestamp without time zone", "timestamp")
    compiled = compiled.replace("timestamp with time zone", "timestamptz")
    if dialect.name == "postgresql" and compiled == "double precision":
        compiled = "float"
    return _SQL_WHITESPACE.sub(" ", compiled).strip()


def _expected_server_default(
    column: sa.Column[Any],
    dialect: sa.Dialect,
) -> str | None:
    if column.server_default is None:
        return None
    argument = column.server_default.arg
    if isinstance(argument, str):
        # SQLAlchemy renders a plain string default as a quoted literal.
        argument = "'" + argument.replace("'", "''") + "'"
    elif isinstance(argument, sa.sql.ClauseElement):
        argument = argument.compile(
            dialect=dialect,
            compile_kwargs={"literal_binds": True},
        )
    return _normalize_sql(argument)


def _constraint_columns(constraint: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(column)
        for column in (
            constraint.get("column_names")
            or constraint.get("constrained_columns")
            or ()
        )
    )


def _foreign_key_signature(constraint: dict[str, Any]) -> tuple[Any, ...]:
    options = constraint.get("options") or {}
    ondelete = options.get("ondelete")
    onupdate = options.get("onupdate")
    return (
        _constraint_columns(constraint),
        str(constraint.get("referred_table")),
        tuple(str(column) for column in constraint.get("referred_columns") or ()),
        _referential_action(ondelete),
        _referential_action(onupdate),
    )


def _referential_action(value: object | None) -> str | None:
    # NO ACTION is the default a database reflects as no option at all.
    action = str(value).upper() if value else None
    return None if action == "NO ACTION" else action


def _ddl_applies_to_dialect(value: object, dialect_name: str) -> bool:
    condition = getattr(value, "_ddl_if", None)
    configured = getattr(condition, "dialect", None)
    if configured is None:
        return True
    if isinstance(configured, str):
        return configured == dialect_name
    return dialect_name in configured


def _assert_check_constraint_contract(
    *,
    table_name: str,
    dialect_name: str,
    actual: dict[str, str | None],
    expected: dict[str, str | None],
) -> None:
    """Validate named checks without mistaking server deparsing for drift.

    PostgreSQL stores parsed expressions rather than their source text.  Its
    reflection output therefore rewrites equivalent SQL such as ``BETWEEN``
    into comparison pairs and ``IN`` into ``ANY (ARRAY[...])``.  Comparing
    that output with SQLAlchemy's source-level compilation would reject a
    valid schema.  Constraint presence and validation state remain runtime
    concerns; applications should keep exact expression drift in their
    immutable migration-to-model contract tests.

    SQLite preserves the declared SQL closely enough to retain the stronger
    expression comparison used by local schema tests.
    """

    actual_names = set(actual)
    expected_names = set(expected)
    if actual_names != expected_names:
        raise RuntimeError(
            f"{table_name} check constraints differ from the runtime contract: "
            f"expected {sorted(expected_names)!r}, found {sorted(actual_names)!r}"
        )
    if dialect_name == "sqlite" and actual != expected:
        raise RuntimeError(
            f"{table_name} check constraints differ from the runtime contract: "
            "expressions do not match"
        )


def _predicate_text(value: object | None) -> str | None:
    normalized = _normalize_sql(value)
    if normalized is None:
        return None
    return normalized.replace('"', "")


def _metadata_index_predicate(index: sa.Index, dialect: sa.Dialect) -> str | None:
    predicate = index.dialect_options[dialect.name].get("where") if (
        dialect.name in ("postgresql", "sqlite")
    ) else None
    if predicate is None:
        return None
    if isinstance(predicate, sa.sql.ClauseElement):
        predicate = predicate.compile(
            dialect=dialect, compile_kwargs={"literal_binds": True, "include_table": False}
        )
    return _predicate_text(predicate)


def _reflected_index_predicates(
    connection: Connection, inspector: sa.Inspector, table_name: str
) -> dict[str, str]:
    key = f"{connection.dialect.name}_where"
    found: dict[str, str] = {}
    for index in inspector.get_indexes(table_name):
        predicate = (index.get("dialect_options") or {}).get(key)
        if index.get("name") is not None and predicate is not None:
            found[str(index["name"])] = _predicate_text(predicate) or ""
    return found


def _assert_postgresql_definitions(
    connection: Connection, table_name: str, table: sa.Table
) -> None:
    """Compare every index and CHECK with what PostgreSQL makes of the metadata.

    PostgreSQL stores parsed expressions, not their source, so comparing its
    reflection with SQLAlchemy's text would refuse an equivalent schema
    (``IN`` comes back as ``= ANY (ARRAY[...])``). Instead the metadata's own
    indexes and checks are created on an empty temporary twin of the table
    (``LIKE`` it) and the server's definitions of both are compared: same
    deparser, so an expression index on another expression, a partial index
    with another predicate, a dropped predicate or a CHECK with another
    expression differ, and equivalent spellings do not. A definition made
    again from its own printed text (a pg_dump restore, a migration that
    re-adds a constraint from ``pg_get_constraintdef``) can print differently
    once more; it passes when the expected definition, put through the same
    round trip on the twin, prints the same. The twin lives in a
    savepoint that is rolled back. A read-only transaction cannot create it;
    there only the comparisons above run.
    """

    if connection.exec_driver_sql("SHOW transaction_read_only").scalar() == "on":
        return
    indexes = [
        index
        for index in table.indexes
        if index.name is not None and _ddl_applies_to_dialect(index, "postgresql")
    ]
    checks = [
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
        and constraint.name is not None
        and _ddl_applies_to_dialect(constraint, "postgresql")
    ]
    if not indexes and not checks:
        return
    preparer = connection.dialect.identifier_preparer
    twin_name = "inator_schema_twin"
    savepoint = connection.begin_nested()
    try:
        connection.exec_driver_sql(
            f"CREATE TEMPORARY TABLE {preparer.quote(twin_name)} "
            f"(LIKE {preparer.format_table(table)})"
        )
        real = preparer.format_table(table)
        twin_relation = f"pg_temp.{preparer.quote(twin_name)}"

        def on_twin(ddl: str, prefix: str, replacement: str) -> str | None:
            # The metadata's own DDL, pointed at the twin. A form the prefix
            # does not match (an option this check does not know) is skipped.
            if not ddl.startswith(prefix):
                return None
            # Compiled for this driver, so a % is already escaped for it.
            return replacement + ddl[len(prefix) :]

        names: dict[str, str] = {}
        unique_indexes: set[str] = set()
        for number, index in enumerate(indexes):
            ddl = str(sa.schema.CreateIndex(index).compile(dialect=connection.dialect))
            unique = "UNIQUE " if index.unique else ""
            twin_index = f"inator_twin_ix_{number}"
            statement = on_twin(
                ddl,
                f"CREATE {unique}INDEX {preparer.format_index(index)} ON {real} ",
                f"CREATE {unique}INDEX {twin_index} ON {twin_relation} ",
            )
            if statement is not None:
                connection.exec_driver_sql(statement)
                names[str(index.name)] = twin_index
                if index.unique:
                    unique_indexes.add(str(index.name))
        check_names: dict[str, str] = {}
        for number, constraint in enumerate(checks):
            ddl = str(sa.schema.AddConstraint(constraint).compile(dialect=connection.dialect))
            twin_check = f"inator_twin_ck_{number}"
            statement = on_twin(
                ddl,
                f"ALTER TABLE {real} ADD CONSTRAINT {preparer.format_constraint(constraint)} ",
                f"ALTER TABLE {twin_relation} ADD CONSTRAINT {twin_check} ",
            )
            if statement is not None:
                connection.exec_driver_sql(statement)
                check_names[str(constraint.name)] = twin_check

        def index_definitions(relation: str) -> dict[str, str]:
            rows = connection.execute(
                sa.text(
                    "SELECT i.relname, pg_get_indexdef(i.oid) FROM pg_index x "
                    "JOIN pg_class i ON i.oid = x.indexrelid "
                    "WHERE x.indrelid = CAST(:relation AS regclass)"
                ),
                {"relation": relation},
            )
            # Everything after the index and table names: method, keys,
            # opclasses, INCLUDE and WHERE.
            return {str(name): str(definition).split(" USING ", 1)[-1] for name, definition in rows}

        def check_definitions(relation: str) -> dict[str, str]:
            rows = connection.execute(
                sa.text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = CAST(:relation AS regclass) AND contype = 'c'"
                ),
                {"relation": relation},
            )
            # NOT VALID is the validation state, a runtime concern.
            return {str(name): str(definition).removesuffix(" NOT VALID") for name, definition in rows}

        def driver_text(sql: str) -> str:
            # Server text run as DDL: a % reaches a format-style driver
            # doubled, as the compiled DDL above does.
            if connection.dialect.paramstyle in ("format", "pyformat"):
                return sql.replace("%", "%%")
            return sql

        # PostgreSQL does not print every expression the way it parses it
        # back: a CHECK `x IN ('a', 'b')` on a varchar column prints as
        # `(x)::text = ANY ((ARRAY['a'::varchar, ...])::text[])`, and that
        # text, added again (a pg_dump restore, a migration re-adding a
        # constraint from pg_get_constraintdef), prints as
        # `ANY (ARRAY[('a'::varchar)::text, ...])`. Same constraint: a
        # definition that differs is compared once more with the expected
        # one after the same round trip on the twin.
        actual_indexes = index_definitions(real)
        expected_indexes = index_definitions(twin_relation)
        for number, (original, twin_index) in enumerate(names.items()):
            expected = expected_indexes.get(twin_index)
            actual = actual_indexes.get(original)
            if expected is None or actual == expected:
                continue
            again_name = f"inator_twin_ix_rt_{number}"
            unique = "UNIQUE " if original in unique_indexes else ""
            connection.exec_driver_sql(
                driver_text(
                    f"CREATE {unique}INDEX {again_name} ON {twin_relation} USING {expected}"
                )
            )
            if index_definitions(twin_relation).get(again_name) != actual:
                raise RuntimeError(
                    f"{table_name} index {original} differs from the runtime "
                    f"contract: expected USING {expected}, found USING {actual}"
                )
        actual_checks = check_definitions(real)
        expected_checks = check_definitions(twin_relation)
        for number, (original, twin_check) in enumerate(check_names.items()):
            expected = expected_checks.get(twin_check)
            actual = actual_checks.get(original)
            if expected is None or actual == expected:
                continue
            again_name = f"inator_twin_ck_rt_{number}"
            connection.exec_driver_sql(
                driver_text(f"ALTER TABLE {twin_relation} ADD CONSTRAINT {again_name} {expected}")
            )
            if check_definitions(twin_relation).get(again_name) != actual:
                raise RuntimeError(
                    f"{table_name} check constraint {original} differs from the "
                    f"runtime contract: expected {expected}, found {actual}"
                )
    finally:
        savepoint.rollback()


class PostgresTriggerDefinition(NamedTuple):
    """What a required PostgreSQL trigger must do.

    Each field is compared exactly with the matching part of
    ``pg_get_triggerdef``, which prints ``CREATE TRIGGER <name> <event> ON
    <table> <options> EXECUTE FUNCTION <call>``:

    - ``event``: timing and events, for example ``"BEFORE INSERT OR UPDATE OF
      server_id, workspace_id"``;
    - ``call``: the function call, for example ``"app_reject_workspace_move()"``.
      PostgreSQL prints a function in the current schema unqualified, whatever
      the migration wrote;
    - ``options``: everything between the table and ``EXECUTE``, that is the
      row or statement level and any ``WHEN``, ``REFERENCING``, ``FROM`` or
      deferrable clause. The default is a row-level trigger without a
      condition; a statement-level or conditional trigger must say so.
    """

    event: str
    call: str
    options: str = "FOR EACH ROW"


_TRIGGER_DEFINITION = re.compile(
    r"^CREATE (?:CONSTRAINT )?TRIGGER .+? "
    r"(?P<event>(?:BEFORE|AFTER|INSTEAD OF) .+?) "
    r'ON (?:[^\s"]|"(?:[^"]|"")*")+ '
    r"(?P<options>.+) EXECUTE (?:FUNCTION|PROCEDURE) (?P<call>.+)$",
    re.DOTALL,
)


def _parse_trigger_definition(definition: str) -> PostgresTriggerDefinition | None:
    match = _TRIGGER_DEFINITION.match(_SQL_WHITESPACE.sub(" ", definition.strip()))
    if match is None:
        return None
    return PostgresTriggerDefinition(
        event=match.group("event"),
        call=match.group("call"),
        options=match.group("options"),
    )


def workspace_guard_triggers(
    metadata: sa.MetaData,
    *,
    immutable_call: str,
    reference_call: str | None,
    exclude: Iterable[str] = (),
    immutable_name: str = "trg_{table}_workspace_immutable",
    reference_name: str = "trg_{table}_{column}_workspace",
) -> dict[tuple[str, str], PostgresTriggerDefinition]:
    """Derive the workspace guard triggers an application's metadata needs.

    Every table with a ``workspace_id`` column, except those in ``exclude``,
    is workspace-owned. Each owned table needs a guard that stops a row from
    changing workspace, fired ``BEFORE UPDATE OF workspace_id`` and calling
    ``immutable_call``. Each foreign key from an owned table to another owned
    table (other than the ``workspace_id`` key itself) needs a guard that
    keeps the reference inside the row's workspace, fired ``BEFORE INSERT OR
    UPDATE OF <column>, workspace_id`` and calling ``reference_call``. Both
    are row-level triggers without a condition.

    Pass ``reference_call=None`` when the application keeps references inside
    the workspace another way, for example with composite ``(id,
    workspace_id)`` foreign keys; only the immutable guards are derived then.
    ``exclude`` removes a table both as an owner and as a reference target.

    ``reference_call``, ``immutable_name`` and ``reference_name`` are format
    strings over ``{table}``, ``{column}`` and ``{target}`` (the referenced
    table); ``immutable_call`` and ``immutable_name`` see only ``{table}``.
    Double any literal brace. Pass the result as
    ``required_postgresql_triggers`` to ``MetadataSchemaContract.build``.
    """

    excluded = frozenset(exclude)
    tables = {table.name: table for table in metadata.tables.values()}
    owned = {
        name
        for name, table in tables.items()
        if "workspace_id" in table.c and name not in excluded
    }
    guards: dict[tuple[str, str], PostgresTriggerDefinition] = {}
    for table in sorted(owned):
        guards[(table, immutable_name.format(table=table))] = PostgresTriggerDefinition(
            event="BEFORE UPDATE OF workspace_id",
            call=immutable_call.format(table=table),
        )
        if reference_call is None:
            continue
        for foreign_key in tables[table].foreign_keys:
            column = foreign_key.parent.name
            target = foreign_key.column.table.name
            if column == "workspace_id" or target not in owned:
                continue
            names = {"table": table, "column": column, "target": target}
            guards[(table, reference_name.format(**names))] = PostgresTriggerDefinition(
                event=f"BEFORE INSERT OR UPDATE OF {column}, workspace_id",
                call=reference_call.format(**names),
            )
    return guards


@dataclass(frozen=True, slots=True)
class MetadataSchemaContract:
    """Validate an Alembic head against an application's SQLAlchemy metadata.

    Each table's columns (type, nullability, server default with literals
    compared case-sensitively), primary key, indexes (columns, uniqueness and
    whether they are partial), unique constraints, CHECK names and foreign
    keys (columns, target, ON DELETE and ON UPDATE) must match. On PostgreSQL
    every index and CHECK is also compared with what the server makes of the
    metadata's own DDL (see ``_assert_postgresql_definitions``): expressions,
    predicates, methods and opclasses, in the server's own spelling. On
    SQLite an index predicate and a CHECK are compared as text; an
    expression index only by name and uniqueness. Not compared: sequences,
    views, functions other than required triggers, comments, privileges and
    row-level security.

    On PostgreSQL every trigger in ``required_postgresql_triggers`` must exist
    and fire in an ordinary session (enabled, not disabled or replica-only).
    A trigger listed in ``postgresql_trigger_definitions`` must also have that
    exact event and function call.
    """

    metadata: sa.MetaData
    allowed_extra_tables: frozenset[str] = field(
        default_factory=lambda: frozenset({"alembic_version"})
    )
    required_postgresql_triggers: frozenset[tuple[str, str]] = field(
        default_factory=frozenset
    )
    postgresql_trigger_definitions: Mapping[
        tuple[str, str], PostgresTriggerDefinition
    ] = field(default_factory=lambda: MappingProxyType({}), hash=False)

    @classmethod
    def build(
        cls,
        metadata: sa.MetaData,
        *,
        allowed_extra_tables: Iterable[str] = ("alembic_version",),
        required_postgresql_triggers: (
            Iterable[tuple[str, str]] | Mapping[tuple[str, str], tuple[str, str] | None]
        ) = (),
    ) -> MetadataSchemaContract:
        """Build an immutable, reusable validation contract.

        ``required_postgresql_triggers`` is either ``(table, trigger)`` pairs
        or a mapping from such a pair to its expected ``(event, call)``; a
        ``None`` value requires the trigger without checking what it does.
        """

        definitions: dict[tuple[str, str], PostgresTriggerDefinition] = {}
        if isinstance(required_postgresql_triggers, Mapping):
            for key, expected in required_postgresql_triggers.items():
                if expected is not None:
                    definitions[key] = PostgresTriggerDefinition(*expected)
        return cls(
            metadata=metadata,
            allowed_extra_tables=frozenset(allowed_extra_tables),
            required_postgresql_triggers=frozenset(required_postgresql_triggers),
            postgresql_trigger_definitions=MappingProxyType(definitions),
        )

    def __call__(self, connection: Connection, expected_head: str) -> None:
        revisions = [
            str(value)
            for value in connection.scalars(
                sa.text("SELECT version_num FROM alembic_version")
            )
        ]
        if revisions != [expected_head]:
            raise RuntimeError(
                f"Expected Alembic head {expected_head}, found {revisions!r}"
            )

        inspector = sa.inspect(connection)
        actual_tables = set(inspector.get_table_names())
        metadata_tables = {table.name: table for table in self.metadata.tables.values()}
        required_tables = set(metadata_tables)
        missing_tables = required_tables - actual_tables
        if missing_tables:
            raise RuntimeError(
                f"Head schema is missing runtime tables: {sorted(missing_tables)!r}"
            )
        unexpected_tables = actual_tables - required_tables - self.allowed_extra_tables
        if unexpected_tables:
            raise RuntimeError(
                f"Head schema contains unexpected tables: {sorted(unexpected_tables)!r}"
            )

        for table_name, table in metadata_tables.items():
            self._validate_table(connection, inspector, table_name, table)

        if connection.dialect.name == "postgresql":
            self._validate_postgresql_extensions(connection)

    @staticmethod
    def _validate_table(
        connection: Connection,
        inspector: sa.Inspector,
        table_name: str,
        table: sa.Table,
    ) -> None:
        expected_columns = set(table.columns.keys())
        actual_column_rows = {
            str(column["name"]): column for column in inspector.get_columns(table_name)
        }
        if set(actual_column_rows) != expected_columns:
            raise RuntimeError(
                f"{table_name} columns differ from the runtime contract: "
                f"{sorted(actual_column_rows)!r}"
            )

        for column in table.columns:
            actual_column = actual_column_rows[column.name]
            expected_type = _type_signature(column.type, connection.dialect)
            actual_type = _type_signature(
                actual_column["type"],
                connection.dialect,
            )
            if actual_type != expected_type:
                raise RuntimeError(
                    f"{table_name}.{column.name} type differs from the runtime "
                    f"contract: expected {expected_type}, found {actual_type}"
                )
            if bool(actual_column.get("nullable")) != bool(column.nullable):
                raise RuntimeError(
                    f"{table_name}.{column.name} nullability differs from the "
                    "runtime contract"
                )
            expected_default = _expected_server_default(
                column,
                connection.dialect,
            )
            actual_default = _normalize_sql(actual_column.get("default"))
            if (
                expected_default is None
                and column is table._autoincrement_column
                and actual_default is not None
                and _SEQUENCE_DEFAULT.match(actual_default)
            ):
                # A SERIAL key: PostgreSQL reflects the sequence the column
                # draws from, which the metadata leaves to the database.
                actual_default = None
            if actual_default != expected_default:
                raise RuntimeError(
                    f"{table_name}.{column.name} default differs from the "
                    f"runtime contract: expected {expected_default!r}, "
                    f"found {actual_default!r}"
                )

        expected_primary_key = tuple(
            column.name for column in table.primary_key.columns
        )
        actual_primary_key = _constraint_columns(
            inspector.get_pk_constraint(table_name)
        )
        if actual_primary_key != expected_primary_key:
            raise RuntimeError(
                f"{table_name} primary key differs from the runtime contract"
            )

        actual_indexes = {
            str(index.get("name")): (
                (
                    tuple(str(column) for column in index.get("column_names") or ())
                    if all(
                        column is not None for column in index.get("column_names") or ()
                    )
                    else None
                ),
                bool(index.get("unique")),
            )
            for index in inspector.get_indexes(table_name)
            if index.get("name") is not None and not index.get("duplicates_constraint")
        }
        # SQLite's inspector intentionally skips expression indexes. Their
        # names and uniqueness are still available from sqlite_master, while
        # domain-specific tests retain responsibility for the exact expression.
        if connection.dialect.name == "sqlite":
            for name, sql in connection.execute(
                sa.text(
                    """
                    SELECT name, sql
                    FROM sqlite_master
                    WHERE type = 'index'
                      AND tbl_name = :table_name
                      AND sql IS NOT NULL
                    """
                ),
                {"table_name": table_name},
            ):
                index_name = str(name)
                if index_name not in actual_indexes:
                    actual_indexes[index_name] = (
                        None,
                        str(sql).lstrip().upper().startswith("CREATE UNIQUE INDEX"),
                    )

        expected_indexes: dict[str, tuple[tuple[str, ...] | None, bool]] = {}
        for index in table.indexes:
            if index.name is None or not _ddl_applies_to_dialect(
                index,
                connection.dialect.name,
            ):
                continue
            plain_columns = (
                tuple(expression.name for expression in index.expressions)
                if all(
                    isinstance(expression, sa.Column)
                    for expression in index.expressions
                )
                else None
            )
            expected_indexes[str(index.name)] = (plain_columns, bool(index.unique))

        if set(actual_indexes) != set(expected_indexes):
            raise RuntimeError(
                f"{table_name} indexes differ from the runtime contract: "
                f"expected {expected_indexes!r}, found {actual_indexes!r}"
            )
        for name, (expected_columns, expected_unique) in expected_indexes.items():
            actual_columns, actual_unique = actual_indexes[name]
            if actual_unique != expected_unique or (
                expected_columns is not None and actual_columns != expected_columns
            ):
                raise RuntimeError(
                    f"{table_name} index {name} differs from the runtime contract: "
                    f"expected {(expected_columns, expected_unique)!r}, "
                    f"found {(actual_columns, actual_unique)!r}"
                )
        # A partial index rebuilt as a full one (or the reverse) changes what
        # uniqueness means: "one live row per e-mail" becomes "one row".
        actual_predicates = _reflected_index_predicates(
            connection, inspector, table_name
        )
        for index in table.indexes:
            if str(index.name) not in expected_indexes:
                continue
            expected_predicate = _metadata_index_predicate(index, connection.dialect)
            actual_predicate = actual_predicates.get(str(index.name))
            if (expected_predicate is None) != (actual_predicate is None) or (
                connection.dialect.name == "sqlite"
                and expected_predicate != actual_predicate
            ):
                raise RuntimeError(
                    f"{table_name} index {index.name} differs from the runtime "
                    f"contract: expected WHERE {expected_predicate!r}, found "
                    f"WHERE {actual_predicate!r}"
                )
        if connection.dialect.name == "postgresql":
            _assert_postgresql_definitions(connection, table_name, table)

        actual_unique_rows = inspector.get_unique_constraints(table_name)
        actual_unique_constraints = {
            _constraint_columns(constraint): constraint.get("name")
            for constraint in actual_unique_rows
        }
        expected_unique_constraints = {
            tuple(column.name for column in constraint.columns): constraint.name
            for constraint in table.constraints
            if isinstance(constraint, sa.UniqueConstraint)
            and _ddl_applies_to_dialect(constraint, connection.dialect.name)
        }
        if set(actual_unique_constraints) != set(expected_unique_constraints):
            raise RuntimeError(
                f"{table_name} unique constraints differ from the runtime contract"
            )
        for columns, expected_name in expected_unique_constraints.items():
            if (
                expected_name is not None
                and actual_unique_constraints.get(columns) != expected_name
            ):
                raise RuntimeError(
                    f"{table_name} unique constraint {expected_name} is invalid"
                )

        actual_check_constraints = {
            str(constraint.get("name")): _normalize_sql(constraint.get("sqltext"))
            for constraint in inspector.get_check_constraints(table_name)
            if constraint.get("name") is not None
        }
        expected_check_constraints = {
            str(constraint.name): _normalize_sql(
                constraint.sqltext.compile(
                    dialect=connection.dialect,
                    compile_kwargs={"literal_binds": True},
                )
            )
            for constraint in table.constraints
            if isinstance(constraint, sa.CheckConstraint)
            and constraint.name is not None
            and _ddl_applies_to_dialect(constraint, connection.dialect.name)
        }
        _assert_check_constraint_contract(
            table_name=table_name,
            dialect_name=connection.dialect.name,
            actual=actual_check_constraints,
            expected=expected_check_constraints,
        )

        actual_foreign_key_rows = inspector.get_foreign_keys(table_name)
        actual_foreign_keys = {
            _foreign_key_signature(constraint): constraint.get("name")
            for constraint in actual_foreign_key_rows
        }
        expected_foreign_keys: dict[tuple[Any, ...], str | None] = {}
        for constraint in table.foreign_key_constraints:
            if not _ddl_applies_to_dialect(
                constraint,
                connection.dialect.name,
            ):
                continue
            referred_tables = {
                element.column.table.name for element in constraint.elements
            }
            if len(referred_tables) != 1:
                raise RuntimeError(
                    f"{table_name} foreign key {constraint.name} targets "
                    "multiple tables"
                )
            signature = (
                tuple(element.parent.name for element in constraint.elements),
                next(iter(referred_tables)),
                tuple(element.column.name for element in constraint.elements),
                _referential_action(constraint.ondelete),
                _referential_action(constraint.onupdate),
            )
            expected_foreign_keys[signature] = constraint.name
        if set(actual_foreign_keys) != set(expected_foreign_keys):
            raise RuntimeError(
                f"{table_name} foreign keys differ from the runtime contract"
            )
        for signature, expected_name in expected_foreign_keys.items():
            if (
                expected_name is not None
                and actual_foreign_keys.get(signature) != expected_name
            ):
                raise RuntimeError(
                    f"{table_name} foreign key {expected_name} is invalid"
                )

    def _validate_postgresql_extensions(self, connection: Connection) -> None:
        invalid_constraints = list(
            connection.execute(
                sa.text(
                    """
                    SELECT c.relname, con.conname
                    FROM pg_constraint con
                    JOIN pg_class c ON c.oid = con.conrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND (
                            NOT con.convalidated
                            OR (con.contype = 'c' AND con.connoinherit)
                      )
                    ORDER BY c.relname, con.conname
                    """
                )
            )
        )
        if invalid_constraints:
            raise RuntimeError(
                "Head schema contains unvalidated or non-inheritable constraints: "
                f"{invalid_constraints!r}"
            )

        required = self.required_postgresql_triggers | set(
            self.postgresql_trigger_definitions
        )
        if not required:
            return
        actual_triggers: dict[tuple[str, str], tuple[bool, str]] = {}
        for table_name, trigger_name, enabled, definition in connection.execute(
            sa.text(
                """
                    SELECT c.relname, t.tgname,
                           -- Fires in an ordinary session: 'O' (origin/local)
                           -- or 'A' (always); not 'D' (disabled) or 'R'
                           -- (replica only).
                           t.tgenabled IN ('O', 'A'),
                           pg_get_triggerdef(t.oid)
                    FROM pg_trigger t
                    JOIN pg_class c ON c.oid = t.tgrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND NOT t.tgisinternal
                    """
            )
        ):
            actual_triggers[(str(table_name), str(trigger_name))] = (
                bool(enabled),
                str(definition),
            )

        missing: list[tuple[str, str]] = []
        disabled: list[tuple[str, str]] = []
        wrong_event: list[tuple[str, str, str, str]] = []
        wrong_options: list[tuple[str, str, str, str]] = []
        wrong_call: list[tuple[str, str, str, str]] = []
        unreadable: list[tuple[str, str, str]] = []
        for key in sorted(required):
            if key not in actual_triggers:
                missing.append(key)
                continue
            enabled, definition = actual_triggers[key]
            if not enabled:
                disabled.append(key)
            expected = self.postgresql_trigger_definitions.get(key)
            if expected is None:
                continue
            actual = _parse_trigger_definition(definition)
            if actual is None:
                unreadable.append((*key, definition))
                continue
            if actual.event != expected.event:
                wrong_event.append((*key, expected.event, actual.event))
            if actual.options != expected.options:
                wrong_options.append((*key, expected.options, actual.options))
            if actual.call != expected.call:
                wrong_call.append((*key, expected.call, actual.call))

        problems = [
            f"{label}: {items!r}"
            for label, items in (
                ("missing", missing),
                ("disabled", disabled),
                ("wrong event (table, trigger, expected, found)", wrong_event),
                (
                    "wrong level or condition (table, trigger, expected, found)",
                    wrong_options,
                ),
                ("wrong function (table, trigger, expected, found)", wrong_call),
                ("unreadable definition (table, trigger, definition)", unreadable),
            )
            if items
        ]
        if problems:
            raise RuntimeError(
                "Head schema has invalid required PostgreSQL triggers: "
                + "; ".join(problems)
            )
