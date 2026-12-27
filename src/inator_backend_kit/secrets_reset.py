"""``secrets-reset``: start again when the encryption keyring is lost for good.

Without its keyring nobody can read an encrypted column again, and the
application refuses to start: a new key would strand what is stored. The way
back is to erase those values, make a new keyring and enter them again. That
cannot be undone, so the command first lists, in the application's words, what
it would erase and how many values that is (never a value), says what stays,
and goes on only after the person types a confirmation phrase.

An application describes its columns once, as a `SecretsReset`, and passes it
to `secret_columns.run_secret_storage_command`; `secret_columns.
ensure_database_keyring(reset_command=...)` then names the command where the
start is refused.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from ._refused_rows import hide_refused_rows
from .migrations import (
    MigrationRuntimeConfig,
    _sqlite_migration_engine,
    acquire_migration_lock,
    resolve_sync_database_url,
)
from .secret_columns import (
    _BATCH_SIZE,
    SecretColumns,
    _known_revisions,
    _row_key,
    _stamped_revisions,
    encrypted_columns,
    encryption_revision_reached,
    lock_secret_tables,
)
from .secret_storage import (
    Keyring,
    SecretStorageError,
    SecretStorageFormat,
    keyring_file_lock,
    read_keyring,
    write_keyring_file,
)

SECRETS_RESET_ACTION = "secrets-reset"


@dataclass(frozen=True, kw_only=True)
class SecretWords:
    """One encrypted column as the person who runs the application knows it.

    ``what`` names the values ("ntfy access tokens"), ``enter_again`` says
    who enters them again and where. By default the value becomes NULL. A
    column that cannot be empty needs one of two rules, and the command
    refuses without one:

    - ``delete_row`` deletes every row that holds a value, and what the
      database deletes with it; its text says what that is ("the proxy; the
      accounts that used it have none");
    - ``refuse`` stops the command before it changes anything while such a
      value is stored; its text says why, or what to do instead.
    """

    what: str
    enter_again: str
    delete_row: str | None = None
    refuse: str | None = None

    def __post_init__(self) -> None:
        for text in (self.what, self.enter_again, self.delete_row, self.refuse):
            if text is not None and not text.strip():
                raise ValueError("The words of an encrypted column cannot be blank")
        if self.delete_row is not None and self.refuse is not None:
            raise ValueError("An encrypted column is either deleted with its row or refused")


@dataclass(frozen=True, kw_only=True)
class SecretsReset:
    """What ``secrets-reset`` needs to know about one application.

    ``command`` is the whole command as an operator types it. ``words`` maps
    ``"table.column"`` to its `SecretWords`, for every encrypted column.
    ``untouched`` names what the command leaves alone. ``migration_config``
    is asked for when the command runs, for the database, the Alembic history
    and the migration lock.
    """

    app: str
    command: str
    words: Mapping[str, SecretWords]
    untouched: str
    encryption_revision: str
    migration_config: Callable[[], MigrationRuntimeConfig]
    version_table: str = "alembic_version"

    @property
    def phrase(self) -> str:
        """What the person types to confirm."""

        return f"erase {self.app} secrets".lower()

    def problems(self, metadata: sa.MetaData, columns: SecretColumns | None = None) -> list[str]:
        """What is missing here for the models; empty when complete.

        For a test in the application, so that a new encrypted column is
        described when it is added and not on the day a keyring is lost.
        """

        columns = encrypted_columns(metadata) if columns is None else columns
        names = {f"{table}.{column}" for table, purposes in columns.items() for column in purposes}
        found = [f"{name} has no words" for name in sorted(names - set(self.words))]
        found += [f"{name} is no encrypted column" for name in sorted(set(self.words) - names)]
        for name in sorted(names & set(self.words)):
            table, _, column = name.partition(".")
            words = self.words[name]
            if (
                not metadata.tables[table].c[column].nullable
                and words.delete_row is None
                and words.refuse is None
            ):
                found.append(f"{name} cannot be empty and has no delete_row or refuse rule")
        return found


@dataclass(frozen=True)
class _Found:
    """One encrypted column in the database: counts only, never a value."""

    table: str
    column: str
    required: bool
    stored: int
    readable: int

    @property
    def name(self) -> str:
        return f"{self.table}.{self.column}"


class _Refused(Exception):
    """The command stops; the message is for the person and holds no value."""


def _keyring_or_reason(
    path: Path, storage_format: SecretStorageFormat
) -> tuple[Keyring | None, str]:
    """The keyring in use, or why there is none. Refuses a file that may be fine."""

    if not path.parent.is_dir() or not os.access(path.parent, os.W_OK | os.X_OK):
        raise _Refused(
            f"The directory of the encryption keyring, {path.parent}, does not exist or cannot "
            "be written. Is its volume mounted? Nothing was changed."
        )
    if os.geteuid() == 0 and path.parent.stat().st_uid != 0:
        raise _Refused(
            f"Run this as the app's user, who owns {path.parent}: a keyring made by root could "
            "not be read by the app. Nothing was changed."
        )
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, f"The encryption keyring is missing: {path}."
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_mode & 0o077
        or not os.access(path, os.R_OK)
    ):
        raise _Refused(
            f"The encryption keyring {path} is there, but the app does not accept the file: it "
            "must be a regular file with mode 0600 that belongs to the app's user. Its keys may "
            "be fine, so correct that and start the app. Nothing was changed."
        )
    try:
        return read_keyring(path, storage_format), ""
    except SecretStorageError:
        return None, f"The encryption keyring is damaged: {path}."


def _require_encrypted_database(
    connection: sa.Connection, scripts: ScriptDirectory, reset: SecretsReset
) -> None:
    tables = {
        name for name in sa.inspect(connection).get_table_names() if not name.startswith("sqlite_")
    }
    if not tables:
        raise _Refused("The database is empty: start the app, it makes its keyring itself.")
    revisions = _stamped_revisions(connection, reset.version_table)
    if (
        revisions is None
        or len(revisions) != 1
        or revisions[0] not in _known_revisions(scripts)
    ):
        raise _Refused(
            f"This is not a database this version of {reset.app} knows: use the version that "
            "last ran on it. Nothing was changed."
        )
    if not encryption_revision_reached(
        connection,
        scripts,
        encryption_revision=reset.encryption_revision,
        version_table=reset.version_table,
    ):
        raise _Refused(
            "This database is from before the app encrypted anything: start the app, it makes "
            "its keyring itself. Nothing was changed."
        )


def _is_readable(value: object, purpose: str, keyring: Keyring | None, prefix: str) -> bool:
    if not isinstance(value, str) or not value.startswith(prefix):
        return True  # Not encrypted by this app, so nothing the lost key took.
    if keyring is None:
        return False
    try:
        keyring.decrypt(value, purpose)
    except SecretStorageError:
        return False
    return True


def _survey(
    connection: sa.Connection,
    columns: SecretColumns,
    keyring: Keyring | None,
    storage_format: SecretStorageFormat,
) -> list[_Found]:
    """Every encrypted column this database has, with its stored and readable values."""

    present = set(sa.inspect(connection).get_table_names())
    found: list[_Found] = []
    for table_name, purposes in columns.items():
        if table_name not in present:
            continue
        table = sa.Table(table_name, sa.MetaData(), autoload_with=connection)
        row_key = _row_key(table)
        for name, purpose in purposes.items():
            if name not in table.c:
                continue
            stored = readable = 0
            statement = (
                sa.select(row_key, table.c[name])
                .where(table.c[name].is_not(None))
                .order_by(row_key)
                .limit(_BATCH_SIZE)
            )
            rows = connection.execute(statement).all()
            while rows:
                stored += len(rows)
                readable += sum(
                    _is_readable(row[1], purpose, keyring, storage_format.envelope_prefix)
                    for row in rows
                )
                rows = connection.execute(statement.where(row_key > rows[-1][0])).all()
            found.append(
                _Found(table_name, name, not table.c[name].nullable, stored, readable)
            )
    return found


def _check_rules(found: list[_Found], reset: SecretsReset) -> None:
    undescribed = [item.name for item in found if item.name not in reset.words]
    if undescribed:
        raise _Refused(
            f"{reset.app} does not say what these encrypted columns hold: "
            f"{', '.join(undescribed)}. Nothing was changed."
        )
    for item in found:
        words = reset.words[item.name]
        if not item.stored:
            continue
        if words.refuse is not None:
            raise _Refused(f"{words.what} ({item.name}): {words.refuse} Nothing was changed.")
        if item.required and words.delete_row is None:
            raise _Refused(
                f"{words.what} ({item.name}) cannot be empty, and {reset.app} has no rule for "
                "erasing them. Nothing was changed."
            )


def _count(number: int, one: str) -> str:
    return f"{number} {one}{'' if number == 1 else 's'}"


def _disclaimer(found: list[_Found], reset: SecretsReset, reason: str) -> str:
    lines = [f"{reset.app}: erase the encrypted values", ""]
    if reason:
        lines.append(reason)
    if not any(item.stored for item in found):
        lines.append("No encrypted value is stored, so nothing is erased:")
    elif reason:
        lines.append("Without the key that wrote them, nobody can read these values again:")
    else:
        lines.append("The encryption keyring still opens these values. They will be erased:")
    lines.append("")
    for item in found:
        words = reset.words[item.name]
        amount = _count(item.stored, "value")
        if item.readable:
            amount += f", {item.readable} of them still readable"
        lines.append(f"  - {words.what} ({item.name}): {amount}")
        if item.stored:
            if words.delete_row is not None:
                lines.append(
                    f"    Deletes {_count(item.stored, 'whole record')}: {words.delete_row}"
                )
            lines.append(f"    To enter again: {words.enter_again}")
    lines += ["", f"Stays as it is: {reset.untouched}", ""]
    if any(item.stored for item in found):
        lines += [
            "The values are erased FOR GOOD. If a backup of the keyring file may exist, stop here,",
            "put it back and start the app: then nothing is lost.",
        ]
    lines.append("Every process of the app must be stopped.")
    return "\n".join(lines)


def _confirm(phrase: str, given: str | None) -> None:
    if given is None:
        if not sys.stdin.isatty():
            raise _Refused(
                "Not confirmed: run this in a terminal and type the phrase, or, in a script, "
                f'add --confirm "{phrase}". Nothing was changed.'
            )
        try:
            given = input(f'\nTo erase them, type "{phrase}": ')
        except EOFError:
            given = ""
    if " ".join(given.split()).lower() != phrase:
        raise _Refused(f'Not confirmed: that is not "{phrase}". Nothing was changed.')


def _erase(connection: sa.Connection, found: list[_Found], reset: SecretsReset) -> None:
    tables = {
        name: sa.Table(name, sa.MetaData(), autoload_with=connection)
        for name in {item.table for item in found}
    }
    stored = [item for item in found if item.stored]
    # Rows first: what goes with its row needs no update.
    for item in stored:
        if reset.words[item.name].delete_row is not None:
            table = tables[item.table]
            connection.execute(sa.delete(table).where(table.c[item.column].is_not(None)))
    for item in stored:
        if reset.words[item.name].delete_row is None:
            table = tables[item.table]
            column = table.c[item.column]
            connection.execute(
                sa.update(table).where(column.is_not(None)).values({item.column: None})
            )
    for item in found:
        column = tables[item.table].c[item.column]
        if connection.scalar(sa.select(sa.func.count()).where(column.is_not(None))):
            raise _Refused(f"The database kept values in {item.name}. Nothing was changed.")


def _move_aside(path: Path) -> Path | None:
    """Rename the old keyring next to itself; None when there was none."""

    if not (path.exists() or path.is_symlink()):
        return None
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    aside = path.with_name(f"{path.name}.replaced-{stamp}")
    number = 1
    while aside.exists() or aside.is_symlink():
        number += 1
        aside = path.with_name(f"{path.name}.replaced-{stamp}-{number}")
    path.rename(aside)
    return aside


def _reset(
    engine: sa.Engine,
    config: MigrationRuntimeConfig,
    scripts: ScriptDirectory,
    path: Path,
    storage_format: SecretStorageFormat,
    columns: SecretColumns,
    reset: SecretsReset,
    shown: list[_Found],
) -> Path | None:
    """Erase and replace the keyring; the database commits last.

    A failure before the commit leaves both as they were. A crash in between
    leaves every value in the database and the old keyring beside the new one.
    """

    with engine.connect() as connection, connection.begin() as transaction:
        acquire_migration_lock(connection, config)
        _require_encrypted_database(connection, scripts, reset)
        lock_secret_tables(connection, {item.table: {} for item in shown})
        with keyring_file_lock(path):
            keyring, _reason = _keyring_or_reason(path, storage_format)
            if _survey(connection, columns, keyring, storage_format) != shown:
                raise _Refused(
                    "The stored values or the keyring changed meanwhile: stop every process of "
                    "the app and run this again. Nothing was changed."
                )
            _erase(connection, shown, reset)
            aside = _move_aside(path)
            try:
                write_keyring_file(path, Keyring.generate(storage_format))
                transaction.commit()
            except BaseException:
                if aside is not None:
                    aside.replace(path)
                else:
                    path.unlink(missing_ok=True)
                raise
            return aside


def run_secrets_reset(
    argv: list[str],
    *,
    reset: SecretsReset,
    keyring_path: Callable[[], Path],
    storage_format: SecretStorageFormat,
    columns: Callable[[], SecretColumns],
) -> int:
    """The ``secrets-reset`` command; returns the exit status (0 only when it was done)."""

    parser = argparse.ArgumentParser(
        prog=reset.command,
        description=(
            f"Erase {reset.app}'s encrypted values and make a new encryption keyring, for when "
            "the old one is lost for good. Lists what it would erase and asks first."
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--confirm",
        metavar="PHRASE",
        help=f'for scripts: the phrase the command asks for, "{reset.phrase}"',
    )
    parser.add_argument(
        "--erase-readable",
        action="store_true",
        help="erase values the present keyring still opens too",
    )
    args = parser.parse_args(argv)
    try:
        config = reset.migration_config()
        scripts = ScriptDirectory.from_config(Config(str(config.alembic_ini_path)))
        path = keyring_path()
        engine = sa.create_engine(
            resolve_sync_database_url(config.database_url),
            poolclass=sa.pool.NullPool,
            hide_parameters=True,
        )
        hide_refused_rows(engine)
        if engine.dialect.name == "sqlite":
            _sqlite_migration_engine(engine, foreign_keys=True)
        keyring, reason = _keyring_or_reason(path, storage_format)
        with engine.connect() as connection, connection.begin():
            if connection.dialect.name == "postgresql":
                connection.exec_driver_sql(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
            _require_encrypted_database(connection, scripts, reset)
            secret_columns = columns()
            found = _survey(connection, secret_columns, keyring, storage_format)
        stored = sum(item.stored for item in found)
        readable = sum(item.readable for item in found)
        if keyring is not None and readable == stored and not (stored and args.erase_readable):
            raise _Refused(
                "Nothing is lost: the encryption keyring opens every stored value "
                f"({stored}). Nothing was changed."
                + (
                    " To erase them all the same and make a new keyring, add --erase-readable."
                    if stored
                    else ""
                )
            )
        _check_rules(found, reset)
        if keyring is not None and readable < stored:
            reason = f"The encryption keyring {path} opens {readable} of the {stored} stored values."
        print(_disclaimer(found, reset, reason))
        if readable and not args.erase_readable:
            raise _Refused(
                f"\n{_count(readable, 'value')} of {stored} can still be read, so not everything "
                "is lost. To erase them too, add --erase-readable. Nothing was changed."
            )
        if stored:
            _confirm(reset.phrase, args.confirm)
        aside = _reset(
            engine, config, scripts, path, storage_format, secret_columns, reset, found
        )
    except _Refused as refusal:
        print(str(refusal), file=sys.stderr)
        return 1
    except SecretStorageError as error:
        print(f"{error}. Nothing was changed.", file=sys.stderr)
        return 1
    except Exception as error:
        # A driver's message can carry the URL or a statement's values: its kind only.
        print(
            f"The reset failed ({type(error).__name__}) and nothing was changed. Check that the "
            "database can be reached, that every process of the app is stopped and that the "
            "keyring's directory can be written.",
            file=sys.stderr,
        )
        return 1
    print(f"\nErased {_count(stored, 'value')}. New encryption keyring: {path}")
    if aside is not None:
        print(f"The old keyring file was kept: {aside}")
    print(
        "Back the new keyring up together with the database (the app does not start "
        "without it), then start the app."
    )
    return 0


__all__ = ["SECRETS_RESET_ACTION", "SecretWords", "SecretsReset", "run_secrets_reset"]
