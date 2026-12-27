"""Encrypted SQLAlchemy columns and the offline and startup operations on them.

`EncryptedText` stores a `secret_storage.Keyring` envelope in a TEXT column
and hands the application back its string (or None). The keyring comes from a
callable the application passes in, typically ``KeyringFile.load``, so
importing the models never reads a key file.

The database helpers work on a column map ``{table: {column: purpose}}``, as
`encrypted_columns` builds from the models. Each table needs a single-column
primary key (``id``, or ``user_id`` as in ``notification_settings``); rows
are walked in its order, 100 at a time, inside the caller's transaction. Nothing here commits, logs a value, a row identity or a driver
error.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.types import Text, TypeDecorator

from ._refused_rows import hide_refused_rows
from .secret_storage import (
    Keyring,
    SecretStorageError,
    SecretStorageFormat,
    add_keyring_key,
    initialize_keyring_file,
    read_keyring,
)

if TYPE_CHECKING:
    from alembic.script import ScriptDirectory

    from .secrets_reset import SecretsReset

SecretColumns = Mapping[str, Mapping[str, str]]
"""``{table name: {column name: purpose}}`` of the encrypted columns."""

_BATCH_SIZE = 100


def _row_key(table: sa.Table) -> sa.Column[Any]:
    """The column rows are walked and updated by: the single-column primary key."""

    key = list(table.primary_key.columns)
    if len(key) == 1:
        return key[0]
    if not key and "id" in table.c:
        return table.c.id
    raise SecretStorageError(f"Encrypted table {table.name} needs a single-column primary key")


class EncryptedText(TypeDecorator[str]):
    """Randomized AEAD storage that keeps the application's str/None API.

    Two writes of one value differ, so equality or search over the column
    means nothing: comparing it with a value raises, SQL NULL tests still
    work. Use a lookup digest (``Keyring.lookup_digest``) in its own column
    for equality lookups.
    """

    impl = Text
    cache_ok = True

    def __init__(self, purpose: str, *, keyring: Callable[[], Keyring]) -> None:
        if not isinstance(purpose, str) or not purpose:
            raise ValueError("An encrypted column needs a non-empty purpose")
        if not callable(keyring):
            raise TypeError("keyring must be a callable returning the Keyring")
        self.purpose = purpose
        self.keyring = keyring
        super().__init__()

    def coerce_compared_value(self, op: Any, value: Any) -> Any:
        if value is not None:
            raise ValueError(
                "Encrypted columns support only NULL predicates; use a dedicated lookup digest"
            )
        return self

    def process_bind_param(self, value: str | None, dialect: sa.Dialect) -> str | None:
        return None if value is None else self.keyring().encrypt(value, self.purpose)

    def process_result_value(self, value: str | None, dialect: sa.Dialect) -> str | None:
        return None if value is None else self.keyring().decrypt(value, self.purpose)


def encrypted_columns(
    metadata: sa.MetaData,
    *,
    types: tuple[type[TypeDecorator[Any]], ...] = (EncryptedText,),
) -> dict[str, dict[str, str]]:
    """Every column of ``metadata`` whose type is one of ``types``, with its purpose.

    ``types`` lets an application add its own encrypted types (they need a
    ``purpose`` attribute); the purpose is the one the column writes with.
    """

    result: dict[str, dict[str, str]] = {}
    for table in metadata.sorted_tables:
        purposes = {
            column.name: column.type.purpose
            for column in table.columns
            if isinstance(column.type, types)
        }
        if purposes:
            result[table.name] = purposes
    return result


@dataclass(frozen=True)
class SecretCell:
    """One non-NULL encrypted cell, as `transform_secret_rows` saw it.

    ``table`` is reflected from the database, so ``table.c`` holds every
    column that exists at the deployed revision.
    """

    connection: sa.Connection
    table: sa.Table
    row_id: Any  # the row's primary key value
    column: str
    purpose: str
    plaintext: str
    legacy_plaintext: bool


CellCheck = Callable[[SecretCell], Mapping[str, Any] | None]
"""An application's extra rule per cell: raise to refuse, or return more
column values for the same row (written only when the transform writes)."""


def transform_secret_rows(
    connection: sa.Connection,
    keyring: Keyring,
    columns: SecretColumns,
    *,
    legacy_plaintext: bool = False,
    verify_only: bool = False,
    check_cell: CellCheck | None = None,
) -> int:
    """Encrypt legacy plaintext, or authenticate and re-encrypt stored envelopes.

    With ``legacy_plaintext`` every non-NULL value is plaintext and gets
    encrypted, even one that looks like an envelope: only a migration that
    knows the database is at the pre-encryption revision may pass it, and
    Alembic's transactional revision stamp keeps it from running twice.
    Otherwise every value must authenticate; one not under the active key is
    re-encrypted under it unless ``verify_only``. Returns the number of cells
    authenticated or encrypted. The caller owns the transaction and must have
    stopped every writer (see `lock_secret_tables`).
    """

    if legacy_plaintext and verify_only:
        raise ValueError("Cannot verify plaintext as encrypted data")
    checked = 0
    for table_name, purposes in columns.items():
        if not purposes:
            continue
        table = sa.Table(table_name, sa.MetaData(), autoload_with=connection)
        row_key = _row_key(table)
        last_id = None
        while True:
            statement = (
                sa.select(row_key.label("id"), *(table.c[name] for name in purposes))
                .order_by(row_key)
                .limit(_BATCH_SIZE)
            )
            if last_id is not None:
                statement = statement.where(row_key > last_id)
            rows = connection.execute(statement).mappings().all()
            if not rows:
                break
            for row in rows:
                changes: dict[str, Any] = {}
                for name, purpose in purposes.items():
                    value = row[name]
                    if value is None:
                        continue
                    if not isinstance(value, str):
                        raise SecretStorageError("Stored secret has an invalid storage type")
                    plaintext = value if legacy_plaintext else keyring.decrypt(value, purpose)
                    checked += 1
                    if not verify_only and (legacy_plaintext or not keyring.is_active(value)):
                        changes[name] = keyring.encrypt(plaintext, purpose)
                    if check_cell is not None:
                        extra = check_cell(
                            SecretCell(
                                connection=connection,
                                table=table,
                                row_id=row["id"],
                                column=name,
                                purpose=purpose,
                                plaintext=plaintext,
                                legacy_plaintext=legacy_plaintext,
                            )
                        )
                        if extra and not verify_only:
                            changes.update(extra)
                if changes:
                    connection.execute(
                        sa.update(table).where(row_key == row["id"]).values(**changes)
                    )
            last_id = rows[-1]["id"]
    return checked


def verify_keyring_sample(
    connection: sa.Connection,
    keyring: Keyring,
    columns: SecretColumns,
    *,
    check_cell: CellCheck | None = None,
) -> int:
    """Prove cheaply that this keyring belongs to this database.

    Authenticates the first and the last non-NULL cell by the table's primary
    key of every listed column that exists in the database (with a UUIDv7
    ``id``, the oldest and the newest): at most two decryptions per
    column, whatever the table sizes. A keyring from another installation,
    or one that lost a still-used key, fails here instead of on the first
    read, and before anything is written under the wrong key. Read-only.
    ``transform_secret_rows(verify_only=True)`` is the full check.
    """

    inspector = sa.inspect(connection)
    present = {str(name) for name in inspector.get_table_names()}
    checked = 0
    for table_name, purposes in columns.items():
        if table_name not in present:
            continue
        existing = {str(column["name"]) for column in inspector.get_columns(table_name)}
        table = sa.Table(table_name, sa.MetaData(), autoload_with=connection)
        row_key = _row_key(table)
        for name, purpose in purposes.items():
            if name not in existing:
                continue
            column = table.c[name]
            for order in (row_key.asc(), row_key.desc()):
                row = connection.execute(
                    sa.select(row_key, column)
                    .where(column.is_not(None))
                    .order_by(order)
                    .limit(1)
                ).first()
                if row is None:
                    break
                try:
                    plaintext = keyring.decrypt(row[1], purpose)
                except SecretStorageError:
                    raise SecretStorageError(
                        "Encryption keyring cannot decrypt this database's secrets; "
                        "restore the keyring that belongs to this database"
                    ) from None
                checked += 1
                if check_cell is not None:
                    check_cell(
                        SecretCell(
                            connection=connection,
                            table=table,
                            row_id=row[0],
                            column=name,
                            purpose=purpose,
                            plaintext=plaintext,
                            legacy_plaintext=False,
                        )
                    )
    return checked


def lock_secret_tables(connection: sa.Connection, columns: SecretColumns) -> None:
    """Fence writers and concurrent rotations until the transaction ends.

    PostgreSQL only (``ACCESS EXCLUSIVE``, 5 s lock timeout); elsewhere a
    no-op.
    """

    if columns and connection.dialect.name == "postgresql":
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        preparer = connection.dialect.identifier_preparer
        tables = ", ".join(preparer.quote(name) for name in sorted(columns))
        connection.exec_driver_sql(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")


def _stamped_revisions(connection: sa.Connection, version_table: str) -> list[str] | None:
    if version_table not in sa.inspect(connection).get_table_names():
        return None
    table = sa.table(version_table, sa.column("version_num"))
    return [str(value) for value in connection.scalars(sa.select(table.c.version_num))]


def _known_revisions(scripts: ScriptDirectory) -> set[str]:
    return {
        str(revision.revision)
        for revision in scripts.walk_revisions(base="base", head="heads")
    }


def _ancestors(scripts: ScriptDirectory, revision: str) -> set[str]:
    return {str(item.revision) for item in scripts.iterate_revisions(revision, "base")}


def encryption_revision_reached(
    connection: sa.Connection,
    scripts: ScriptDirectory,
    *,
    encryption_revision: str,
    version_table: str = "alembic_version",
) -> bool:
    """Whether the database is stamped at or after ``encryption_revision``.

    False for an unstamped database, several stamps or an unknown revision:
    those are the migration preflight's to refuse, and a database before the
    revision still holds plaintext its migration will encrypt.
    """

    revisions = _stamped_revisions(connection, version_table)
    if revisions is None or len(revisions) != 1:
        return False
    if revisions[0] not in _known_revisions(scripts):
        return False
    return encryption_revision in _ancestors(scripts, revisions[0])


def _with_way_back(problem: str, reset_command: str | None) -> str:
    if reset_command is None:
        return problem
    return (
        f"{problem}. If no copy of it is left, this command lists the encrypted values and, "
        f"once you confirm, erases them and makes a new keyring: {reset_command}"
    )


def ensure_database_keyring(
    connection: sa.Connection,
    scripts: ScriptDirectory,
    path: Path,
    storage_format: SecretStorageFormat,
    *,
    encryption_revision: str,
    verify: Callable[[sa.Connection, Keyring], object],
    version_table: str = "alembic_version",
    reset_command: str | None = None,
) -> bool:
    """Check an existing keyring against the database, or create a missing one.

    An existing keyring is read without touching its directory (read-only
    secret mounts work) and, once the database is at ``encryption_revision``,
    must pass ``verify(connection, keyring)`` (for example
    `verify_keyring_sample` or a full ``transform_secret_rows`` check).

    A missing keyring is created only for an empty database or one stamped
    at a known revision before ``encryption_revision``; an encrypted,
    unknown, ambiguous or unstamped non-empty database refuses instead of
    getting a replacement key its data cannot use. The caller must hold the
    migration advisory lock on ``connection`` until its transaction ends and
    call this after taking it. Returns True when a keyring was created. The
    database is only read.

    ``reset_command`` is the application's ``secrets-reset`` command as an
    operator types it (`secrets_reset.SecretsReset.command`): a refusal over
    a missing, unusable or foreign keyring then names it.
    """

    if path.exists() or path.is_symlink():
        try:
            keyring = read_keyring(path, storage_format)
            if encryption_revision_reached(
                connection,
                scripts,
                encryption_revision=encryption_revision,
                version_table=version_table,
            ):
                verify(connection, keyring)
        except SecretStorageError as error:
            raise SecretStorageError(_with_way_back(str(error), reset_command)) from None
        return False

    if len(scripts.get_heads()) != 1:
        raise SecretStorageError("Cannot initialize keyring with ambiguous migration history")
    known = _known_revisions(scripts)
    if encryption_revision not in known:
        raise SecretStorageError("Cannot locate the encryption migration boundary")
    tables = {
        str(name)
        for name in sa.inspect(connection).get_table_names()
        if not str(name).startswith("sqlite_")
    }
    if tables:
        revisions = _stamped_revisions(connection, version_table)
        if revisions is None:
            raise SecretStorageError(
                "Cannot initialize keyring for an unstamped non-empty database"
            )
        if len(revisions) != 1 or revisions[0] not in known:
            raise SecretStorageError(
                "Cannot initialize keyring for an unknown or ambiguous database revision"
            )
        if encryption_revision in _ancestors(scripts, revisions[0]):
            raise SecretStorageError(
                _with_way_back(
                    "Encryption keyring is missing for an encrypted database; "
                    "restore the original keyring instead of generating a replacement",
                    reset_command,
                )
            )
    return initialize_keyring_file(path, storage_format)


def _process_database(
    database_url: str,
    keyring: Keyring,
    columns: Callable[[], SecretColumns],
    *,
    rotate: bool,
    check_cell: CellCheck | None,
) -> int:
    from .migrations import resolve_sync_database_url

    engine = sa.create_engine(
        resolve_sync_database_url(database_url), hide_parameters=True, echo=False
    )
    hide_refused_rows(engine)
    try:
        with engine.begin() as connection:
            secret_columns = columns()
            if rotate:
                lock_secret_tables(connection, secret_columns)
            elif connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
            return transform_secret_rows(
                connection,
                keyring,
                secret_columns,
                verify_only=not rotate,
                check_cell=check_cell,
            )
    finally:
        engine.dispose()


def run_secret_storage_command(
    argv: list[str] | None,
    *,
    keyring_path: Callable[[], Path],
    storage_format: SecretStorageFormat,
    database_url: Callable[[], str],
    columns: Callable[[], SecretColumns],
    check_cell: CellCheck | None = None,
    description: str | None = None,
    secrets_reset: SecretsReset | None = None,
) -> int:
    """The ``add-key`` / ``reencrypt`` / ``verify`` command; returns the exit status.

    ``add-key`` adds a new active key to the file, ``reencrypt`` moves every
    stored value to the active key in one locked transaction, ``verify``
    authenticates every stored value read-only. The first two require
    ``--offline``: every application writer must be stopped. Arguments are
    actions and flags only, never credentials, and no failure prints a
    value, the database URL or a driver error.

    With ``secrets_reset`` there is a fourth action, ``secrets-reset``: it
    erases every encrypted value and makes a new keyring when the old one is
    lost, after a typed confirmation (`secrets_reset.run_secrets_reset`).
    """

    argv = sys.argv[1:] if argv is None else argv
    actions = ["add-key", "reencrypt", "verify"]
    if secrets_reset is not None:
        from .secrets_reset import SECRETS_RESET_ACTION, run_secrets_reset

        if argv[:1] == [SECRETS_RESET_ACTION]:
            return run_secrets_reset(
                argv[1:],
                reset=secrets_reset,
                keyring_path=keyring_path,
                storage_format=storage_format,
                columns=columns,
            )
        actions.append(SECRETS_RESET_ACTION)
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("action", choices=actions)
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Acknowledge all application/background writers are stopped",
    )
    args = parser.parse_args(argv)
    if args.action == "secrets-reset":
        parser.error("secrets-reset comes first, then its options")
    if args.action in {"add-key", "reencrypt"} and not args.offline:
        parser.error("stop all application writers and supply --offline")
    try:
        path = keyring_path()
        if args.action == "add-key":
            add_keyring_key(path, storage_format)
            print(
                "New active encryption key saved; old keys retained. "
                "Reencrypt and restart all writers."
            )
        else:
            count = _process_database(
                database_url(),
                read_keyring(path, storage_format),
                columns,
                rotate=args.action == "reencrypt",
                check_cell=check_cell,
            )
            print(f"Encrypted secret cells authenticated: {count}")
        return 0
    except Exception:
        # SQL and driver errors can carry statement parameters: never print them.
        print(
            "Secret storage operation failed; check key-file configuration "
            "and offline database prerequisites."
        )
        return 1
