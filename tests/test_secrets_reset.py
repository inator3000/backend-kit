"""``secrets-reset`` on SQLite and, when a server is configured, on PostgreSQL.

PostgreSQL runs only with INATOR_BACKEND_KIT_TEST_POSTGRES_URL (see
``test_secret_columns_postgres.py``); each test there has its own schema.
"""

from __future__ import annotations

import os
import stat
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import quote

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.script import ScriptDirectory

from inator_backend_kit import secrets_reset
from inator_backend_kit.migrations import (
    MigrationRuntimeConfig,
    acquire_migration_lock,
    resolve_sync_database_url,
)
from inator_backend_kit.secret_columns import (
    EncryptedText,
    encrypted_columns,
    ensure_database_keyring,
    run_secret_storage_command,
    verify_keyring_sample,
)
from inator_backend_kit.secret_storage import (
    Keyring,
    SecretStorageError,
    SecretStorageFormat,
    initialize_keyring_file,
    read_keyring,
    write_keyring_file,
)
from inator_backend_kit.secrets_reset import SecretsReset, SecretWords

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
FORMAT = SecretStorageFormat("example:enc:v1:")
COMMAND = "docker compose run --rm app python -m scripts.secret_storage secrets-reset"
PHRASE = "erase example secrets"


def _no_keyring() -> Keyring:
    raise AssertionError("the command must not use the application's keyring")


def _secret(name: str) -> EncryptedText:
    return EncryptedText(name, keyring=_no_keyring)


METADATA = sa.MetaData()
NOTIFY = sa.Table(
    "notification_settings",
    METADATA,
    sa.Column("user_id", sa.Integer, primary_key=True),
    sa.Column("topic", sa.String(100)),
    sa.Column("token", _secret("notification_settings.token")),
)
PROXIES = sa.Table(
    "proxies",
    METADATA,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("url", _secret("proxies.url"), nullable=False),
)
ACCOUNTS = sa.Table(
    "accounts",
    METADATA,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("login", sa.String(50)),
    sa.Column("proxy_id", sa.ForeignKey("proxies.id", ondelete="SET NULL")),
)
COLUMNS = encrypted_columns(METADATA)

WORDS = {
    "notification_settings.token": SecretWords(
        what="ntfy access tokens", enter_again="each person, under Settings, Notifications"
    ),
    "proxies.url": SecretWords(
        what="proxy addresses",
        enter_again="an admin, under Proxies",
        delete_row="the proxy; accounts that used it have none",
    ),
}


@dataclass
class Install:
    """One installation: its database, its keyring file and what it says of itself."""

    engine: sa.Engine
    path: Path
    reset: SecretsReset

    def run(self, *argv: str, reset: SecretsReset | None = None) -> int:
        return run_secret_storage_command(
            ["secrets-reset", *argv],
            keyring_path=lambda: self.path,
            storage_format=FORMAT,
            database_url=lambda: pytest.fail("the reset uses the migration configuration"),
            columns=lambda: COLUMNS,
            secrets_reset=reset or self.reset,
        )

    def store(self, keyring: Keyring) -> None:
        with self.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO notification_settings (user_id, topic, token) VALUES "
                f"(1, 'alerts', '{keyring.encrypt('tk_secret_one', 'notification_settings.token')}'), "
                f"(2, 'kitchen', '{keyring.encrypt('tk_secret_two', 'notification_settings.token')}'), "
                "(3, 'quiet', NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO proxies (id, url) VALUES "
                f"(1, '{keyring.encrypt('http://u:secret@p', 'proxies.url')}')"
            )
            connection.exec_driver_sql(
                "INSERT INTO accounts (id, login, proxy_id) VALUES (1, 'anna', 1)"
            )

    def rows(self) -> dict[str, list[tuple]]:
        with self.engine.connect() as connection:
            return {
                table: [
                    tuple(row)
                    for row in connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY 1")
                ]
                for table in ("notification_settings", "proxies", "accounts")
            }

    def files(self) -> dict[str, bytes]:
        return {
            item.name: item.read_bytes()
            for item in self.path.parent.iterdir()
            if not item.name.endswith(".lock")
        }

    def start(self) -> bool:
        """The start-up check: True when it made a keyring."""

        scripts = ScriptDirectory.from_config(
            Config(str(self.reset.migration_config().alembic_ini_path))
        )
        with self.engine.begin() as connection:
            return ensure_database_keyring(
                connection,
                scripts,
                self.path,
                FORMAT,
                encryption_revision="r2",
                verify=lambda conn, ring: verify_keyring_sample(conn, ring, COLUMNS),
                reset_command=self.reset.command,
            )


ON_POSTGRESQL = pytest.param(
    "postgresql",
    marks=pytest.mark.skipif(
        not POSTGRES_URL, reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set"
    ),
)


@pytest.fixture(params=["sqlite", ON_POSTGRESQL])
def install(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Install]:
    """An encrypted database at r3 with three secrets, and its keyring."""

    versions = tmp_path / "migrations" / "versions"
    versions.mkdir(parents=True)
    for revision, down in (("r1", None), ("r2", "r1"), ("r3", "r2")):
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {down!r}\n"
            "branch_labels = None\ndepends_on = None\n"
        )
    ini = tmp_path / "alembic.ini"
    ini.write_text(f"[alembic]\nscript_location = {tmp_path / 'migrations'}\n")

    schema = f"kit_reset_{uuid.uuid4().hex[:12]}"
    if request.param == "sqlite":
        url = f"sqlite+aiosqlite:///{tmp_path / 'app.db'}"
    else:
        url = f"{POSTGRES_URL}?options={quote(f'-csearch_path={schema}')}"
        admin = sa.create_engine(resolve_sync_database_url(POSTGRES_URL))
        with admin.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
    engine = sa.create_engine(resolve_sync_database_url(url), poolclass=sa.pool.NullPool)
    with engine.begin() as connection:
        METADATA.create_all(connection)
        connection.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('r3')")
    path = tmp_path / "keys" / "keyring.json"
    initialize_keyring_file(path, FORMAT)
    install = Install(
        engine=engine,
        path=path,
        reset=SecretsReset(
            app="Example",
            command=COMMAND,
            words=WORDS,
            untouched="accounts and their history",
            encryption_revision="r2",
            migration_config=lambda: MigrationRuntimeConfig(
                app_namespace=f"example-{schema}",
                database_url=url,
                alembic_ini_path=ini,
                advisory_lock_timeout_seconds=1,
            ),
        ),
    )
    install.store(read_keyring(path, FORMAT))
    try:
        yield install
    finally:
        engine.dispose()
        if request.param == "postgresql":
            with admin.begin() as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
            admin.dispose()


ERASED = {
    "notification_settings": [(1, "alerts", None), (2, "kitchen", None), (3, "quiet", None)],
    "proxies": [],
    "accounts": [(1, "anna", None)],
}


def _type(monkeypatch: pytest.MonkeyPatch, answer: str | Callable[[], str]) -> list[str]:
    """A person at a terminal who types ``answer``; returns the prompts shown."""

    prompts: list[str] = []

    def ask(prompt: str = "") -> str:
        prompts.append(prompt)
        return answer if isinstance(answer, str) else answer()

    monkeypatch.setattr("sys.stdin", type("Terminal", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", ask)
    return prompts


def test_a_lost_keyring_is_replaced_once_the_person_types_the_phrase(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install.path.unlink()
    with pytest.raises(SecretStorageError) as refused:
        install.start()
    assert COMMAND in str(refused.value)
    prompts = _type(monkeypatch, "  Erase example SECRETS ")

    assert install.run() == 0

    shown = capsys.readouterr().out
    assert "ntfy access tokens (notification_settings.token): 2 values" in shown
    assert "proxy addresses (proxies.url): 1 value" in shown
    assert "the proxy; accounts that used it have none" in shown
    assert "each person, under Settings, Notifications" in shown
    assert "accounts and their history" in shown
    assert "FOR GOOD" in shown
    assert PHRASE in prompts[0]
    # The app does not start without the keyring, so a backup holds both.
    assert "Back the new keyring up together with the database" in shown
    # Never a value, readable or encrypted.
    assert "secret_" not in shown and "example:enc" not in shown
    assert install.rows() == ERASED
    assert stat.S_IMODE(install.path.stat().st_mode) == 0o600
    # The application starts, with the keyring the command made.
    assert install.start() is False


@pytest.mark.parametrize("answer", ["", "y", "yes", "erase", "erase another secrets"])
def test_anything_but_the_phrase_changes_nothing(
    install: Install, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    install.path.unlink()
    rows, files = install.rows(), install.files()
    _type(monkeypatch, answer)

    assert install.run() == 1

    assert (install.rows(), install.files()) == (rows, files)


def test_a_script_repeats_the_phrase_and_yes_is_no_option(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install.path.unlink()
    rows = install.rows()
    monkeypatch.setattr("sys.stdin", open(os.devnull))

    assert install.run() == 1
    unconfirmed = capsys.readouterr()
    assert "2 values" in unconfirmed.out  # still a way to see what is stored
    assert f'--confirm "{PHRASE}"' in unconfirmed.err
    assert install.run("--confirm", "yes") == 1
    with pytest.raises(SystemExit):
        install.run("--yes")
    assert install.rows() == rows

    assert install.run("--confirm", PHRASE) == 0
    assert install.rows() == ERASED


def test_a_keyring_that_still_opens_everything_stops_it(
    install: Install, capsys: pytest.CaptureFixture[str]
) -> None:
    rows, files = install.rows(), install.files()

    assert install.run("--confirm", PHRASE) == 1

    assert "Nothing is lost" in capsys.readouterr().err
    assert (install.rows(), install.files()) == (rows, files)

    old = install.path.read_bytes()
    assert install.run("--confirm", PHRASE, "--erase-readable") == 0
    assert install.rows() == ERASED
    kept = [data for name, data in install.files().items() if name != "keyring.json"]
    assert kept == [old]
    assert install.path.read_bytes() != old


def test_one_value_that_can_still_be_read_needs_the_explicit_option(
    install: Install, capsys: pytest.CaptureFixture[str]
) -> None:
    # A new keyring was put in by hand and one token entered again under it.
    replacement = Keyring.generate(FORMAT)
    write_keyring_file(install.path, replacement)
    value = replacement.encrypt("new", "notification_settings.token")
    with install.engine.begin() as connection:
        connection.exec_driver_sql(
            f"UPDATE notification_settings SET token = '{value}' WHERE user_id = 2"
        )
    rows, files = install.rows(), install.files()

    assert install.run("--confirm", PHRASE) == 1

    captured = capsys.readouterr()
    assert "2 values, 1 of them still readable" in captured.out
    assert "--erase-readable" in captured.err
    assert (install.rows(), install.files()) == (rows, files)
    assert install.run("--confirm", PHRASE, "--erase-readable") == 0


def test_another_installations_or_a_damaged_keyring_is_kept_aside(install: Install) -> None:
    for number, content in enumerate(("foreign", "damaged")):
        if content == "foreign":
            write_keyring_file(install.path, Keyring.generate(FORMAT))
        else:
            with install.engine.begin() as connection:
                for table in ("accounts", "proxies", "notification_settings"):
                    connection.exec_driver_sql(f"DELETE FROM {table}")
            install.store(Keyring.generate(FORMAT))
            install.path.write_text("{ not a keyring")
        old = install.path.read_bytes()
        with pytest.raises(SecretStorageError) as refused:
            install.start()
        assert COMMAND in str(refused.value)

        assert install.run("--confirm", PHRASE) == 0

        assert install.rows() == ERASED
        files = install.files()
        assert len(files) == number + 2
        assert old in files.values()
        assert install.start() is False


def test_nothing_stored_needs_no_confirmation(
    install: Install, capsys: pytest.CaptureFixture[str]
) -> None:
    with install.engine.begin() as connection:
        connection.exec_driver_sql("UPDATE notification_settings SET token = NULL")
        connection.exec_driver_sql("DELETE FROM proxies")
    install.path.unlink()

    assert install.run() == 0

    assert "nothing is erased" in capsys.readouterr().out
    assert install.start() is False


def test_a_column_that_cannot_be_empty_needs_a_rule(
    install: Install, capsys: pytest.CaptureFixture[str]
) -> None:
    install.path.unlink()
    rows, files = install.rows(), install.files()
    plain = SecretWords(what="proxy addresses", enter_again="an admin")
    without_rule = replace(install.reset, words={**WORDS, "proxies.url": plain})
    refusing = replace(
        install.reset,
        words={**WORDS, "proxies.url": replace(plain, refuse="Export the proxies first.")},
    )
    undescribed = replace(
        install.reset, words={"proxies.url": WORDS["proxies.url"]}
    )

    assert install.run("--confirm", PHRASE, reset=without_rule) == 1
    assert "proxies.url" in capsys.readouterr().err
    assert install.run("--confirm", PHRASE, reset=refusing) == 1
    assert "Export the proxies first." in capsys.readouterr().err
    assert install.run("--confirm", PHRASE, reset=undescribed) == 1
    assert "notification_settings.token" in capsys.readouterr().err
    assert (install.rows(), install.files()) == (rows, files)

    # A rule is about stored values: without any, the column is no obstacle.
    with install.engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM accounts")
        connection.exec_driver_sql("DELETE FROM proxies")
    assert install.run("--confirm", PHRASE, reset=refusing) == 0


def test_a_failure_at_the_end_leaves_the_values_and_the_old_keyring(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_keyring_file(install.path, Keyring.generate(FORMAT))
    rows, files = install.rows(), install.files()

    def full_disk(path: Path, keyring: Keyring) -> None:
        path.write_text("half a keyr")
        raise OSError("No space left on device: secret_path")

    monkeypatch.setattr(secrets_reset, "write_keyring_file", full_disk)
    assert install.run("--confirm", PHRASE) == 1
    assert "secret_path" not in "".join(capsys.readouterr())
    assert (install.rows(), install.files()) == (rows, files)

    # The database refuses the commit after the new keyring is written.
    monkeypatch.undo()
    monkeypatch.setattr(
        sa.engine.RootTransaction,
        "commit",
        lambda self: (_ for _ in ()).throw(RuntimeError("connection lost")),
    )
    assert install.run("--confirm", PHRASE) == 1
    monkeypatch.undo()
    assert (install.rows(), install.files()) == (rows, files)


def test_a_value_stored_while_the_person_reads_stops_it(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    install.path.unlink()

    def store_and_answer() -> str:
        with install.engine.begin() as connection:
            connection.exec_driver_sql(
                "UPDATE notification_settings SET token = 'example:enc:v1:x:y' WHERE user_id = 3"
            )
        return PHRASE

    _type(monkeypatch, store_and_answer)

    assert install.run() == 1
    assert "changed meanwhile" in capsys.readouterr().err
    assert len(install.rows()["proxies"]) == 1
    assert install.files() == {}


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ("UPDATE alembic_version SET version_num = 'r1'", "before the app encrypted"),
        ("UPDATE alembic_version SET version_num = 'r9'", "not a database this version"),
        ("DROP TABLE alembic_version", "not a database this version"),
    ],
)
def test_a_database_it_does_not_know_is_left_alone(
    install: Install, capsys: pytest.CaptureFixture[str], statement: str, message: str
) -> None:
    install.path.unlink()
    rows = install.rows()
    with install.engine.begin() as connection:
        connection.exec_driver_sql(statement)

    assert install.run("--confirm", PHRASE) == 1

    assert message in capsys.readouterr().err
    assert install.rows() == rows
    assert install.files() == {}


def test_a_keyring_that_may_be_fine_or_a_missing_volume_is_not_a_lost_key(
    install: Install, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = install.rows()
    install.path.chmod(0o644)
    assert install.run("--confirm", PHRASE, "--erase-readable") == 1
    assert "0600" in capsys.readouterr().err

    unmounted = replace(install)
    unmounted.path = tmp_path / "not-mounted" / "keyring.json"
    assert unmounted.run("--confirm", PHRASE) == 1
    assert "volume" in capsys.readouterr().err
    assert not unmounted.path.parent.exists()
    assert install.rows() == rows


def test_a_keyring_of_another_user_is_not_a_lost_key(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows, files = install.rows(), install.files()
    install.path.chmod(0o000)
    if os.geteuid() == 0:  # root reads it all the same
        access = os.access
        monkeypatch.setattr(
            os, "access", lambda path, mode: mode != os.R_OK and access(path, mode)
        )

    assert install.run("--confirm", PHRASE, "--erase-readable") == 1

    assert "may be fine" in capsys.readouterr().err
    install.path.chmod(0o600)
    assert (install.rows(), install.files()) == (rows, files)


def test_root_makes_no_keyring_the_app_could_not_read(
    install: Install, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rows, files = install.rows(), install.files()
    if os.geteuid() == 0:
        os.chown(install.path.parent, 10001, 10001)
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    assert install.run("--confirm", PHRASE, "--erase-readable") == 1

    assert "as the app's user" in capsys.readouterr().err
    assert (install.rows(), install.files()) == (rows, files)


# SQLite has no migration lock.
@pytest.mark.parametrize("install", [ON_POSTGRESQL], indirect=True)
def test_it_waits_its_turn_behind_a_migration(install: Install) -> None:
    install.path.unlink()
    rows = install.rows()
    with install.engine.begin() as migration:
        acquire_migration_lock(migration, install.reset.migration_config())
        assert install.run("--confirm", PHRASE) == 1  # after the lock timeout
    assert install.rows() == rows
    assert install.run("--confirm", PHRASE) == 0


def test_an_application_can_test_that_every_column_is_described(install: Install) -> None:
    assert install.reset.problems(METADATA) == []

    plain = SecretWords(what="proxy addresses", enter_again="an admin")
    incomplete = replace(install.reset, words={"proxies.url": plain, "gone.token": plain})
    assert incomplete.problems(METADATA) == [
        "notification_settings.token has no words",
        "gone.token is no encrypted column",
        "proxies.url cannot be empty and has no delete_row or refuse rule",
    ]


def test_words_are_said_and_have_one_rule() -> None:
    with pytest.raises(ValueError):
        SecretWords(what=" ", enter_again="an admin")
    with pytest.raises(ValueError):
        SecretWords(what="keys", enter_again="an admin", delete_row="the row", refuse="No.")
