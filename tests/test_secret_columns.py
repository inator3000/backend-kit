"""`EncryptedText` and the offline and startup secret-storage operations, on SQLite.

The same column type and transforms run against PostgreSQL in
``test_secret_columns_postgres.py``.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import sqlite
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit.secret_columns import (
    EncryptedText,
    SecretCell,
    encrypted_columns,
    encryption_revision_reached,
    ensure_database_keyring,
    lock_secret_tables,
    run_secret_storage_command,
    transform_secret_rows,
    verify_keyring_sample,
)
from inator_backend_kit.secret_storage import (
    Keyring,
    KeyringFile,
    SecretStorageError,
    SecretStorageFormat,
    initialize_keyring_file,
    read_keyring,
    write_keyring_file,
)

STEAM = SecretStorageFormat("steaminator:enc:v1:", lookup_key=True)
PROXY_DOMAIN = "steaminator:proxy-url:v1"


class _Holder:
    """The application's keyring source; tests swap what it returns."""

    keyring: Keyring = Keyring.generate(STEAM)

    @classmethod
    def get(cls) -> Keyring:
        return cls.keyring


class Base(DeclarativeBase):
    pass


class Proxy(Base):
    __tablename__ = "proxies"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(EncryptedText("proxies.url", keyring=_Holder.get))
    url_digest: Mapped[str | None] = mapped_column(sa.String(64))


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    login: Mapped[str] = mapped_column(sa.String(50))
    password: Mapped[str] = mapped_column(
        EncryptedText("accounts.password", keyring=_Holder.get)
    )
    token: Mapped[str | None] = mapped_column(
        EncryptedText("accounts.token", keyring=_Holder.get)
    )


COLUMNS = {
    "proxies": {"url": "proxies.url"},
    "accounts": {"password": "accounts.password", "token": "accounts.token"},
}


@pytest.fixture
def keyring() -> Iterator[Keyring]:
    previous = _Holder.keyring
    _Holder.keyring = Keyring.generate(STEAM)
    try:
        yield _Holder.keyring
    finally:
        _Holder.keyring = previous


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[sa.Engine]:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'app.db'}")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _raw(connection: sa.Connection, table: str) -> list[tuple]:
    return list(connection.exec_driver_sql(f"SELECT * FROM {table} ORDER BY id"))


def _insert_plaintext(connection: sa.Connection, count: int) -> None:
    for index in range(1, count + 1):
        connection.exec_driver_sql(
            "INSERT INTO accounts (id, login, password, token) VALUES (?, ?, ?, ?)",
            (index, f"user{index}", f"pw-{index}", None if index % 3 else f"tok-{index}"),
        )


# -- the column type ----------------------------------------------------------


def test_encrypted_text_round_trips_and_stores_only_an_envelope(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add(Account(id=1, login="a", password="hunter2", token=None))
        session.commit()
    with engine.connect() as connection:
        (_, login, password, token) = _raw(connection, "accounts")[0]
    assert login == "a" and token is None
    assert password.startswith(f"steaminator:enc:v1:{keyring.active}:")
    assert "hunter2" not in password
    assert keyring.decrypt(password, "accounts.password") == "hunter2"
    with Session(engine) as session:
        account = session.get(Account, 1)
        assert account is not None
        assert (account.password, account.token) == ("hunter2", None)


def test_the_same_value_encrypts_differently_each_time(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add_all([Account(id=1, login="a", password="same"), Account(id=2, login="b", password="same")])
        session.commit()
    with engine.connect() as connection:
        first, second = (row[2] for row in _raw(connection, "accounts"))
    assert first != second


def test_a_value_is_bound_to_its_column(engine: sa.Engine, keyring: Keyring) -> None:
    with Session(engine) as session:
        session.add(Account(id=1, login="a", password="pw", token="tok"))
        session.commit()
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE accounts SET token = password")
    with Session(engine) as session, pytest.raises(SecretStorageError):
        session.get(Account, 1)


def test_comparing_an_encrypted_column_with_a_value_is_refused() -> None:
    for build in (
        lambda: Account.password == "hunter2",
        lambda: Account.password != "hunter2",
        lambda: Account.password.in_(["hunter2"]),
        lambda: sa.select(Account).where(Account.token == "x"),
    ):
        with pytest.raises(ValueError, match="only NULL predicates"):
            build()


def test_null_predicates_still_work(engine: sa.Engine, keyring: Keyring) -> None:
    with Session(engine) as session:
        session.add_all(
            [Account(id=1, login="a", password="p", token=None), Account(id=2, login="b", password="p", token="t")]
        )
        session.commit()
        assert session.scalars(sa.select(Account.id).where(Account.token.is_(None))).all() == [1]
        assert session.scalars(sa.select(Account.id).where(Account.token.is_not(None))).all() == [2]
        assert session.scalars(sa.select(Account.id).where(Account.token == None)).all() == [1]  # noqa: E711


def test_the_keyring_is_asked_for_only_when_a_value_moves() -> None:
    calls: list[int] = []

    def keyring() -> Keyring:
        calls.append(1)
        raise SecretStorageError("Encryption keyring is missing, unreadable or invalid")

    column_type = EncryptedText("t.c", keyring=keyring)
    table = sa.Table("t", sa.MetaData(), sa.Column("id", sa.Integer, primary_key=True), sa.Column("c", column_type))
    assert calls == [] and table.c.c.type.purpose == "t.c"
    assert column_type.process_bind_param(None, sqlite.dialect()) is None
    assert calls == []
    with pytest.raises(SecretStorageError):
        column_type.process_bind_param("value", sqlite.dialect())
    assert calls == [1]


def test_a_keyring_file_load_is_a_keyring_source(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    source = KeyringFile(lambda: path, STEAM)
    column_type = EncryptedText("t.c", keyring=source.load)
    dialect = sqlite.dialect()
    stored = column_type.process_bind_param("v", dialect)
    assert read_keyring(path, STEAM).decrypt(stored, "t.c") == "v"


def test_an_application_subclass_binds_its_keyring_once(tmp_path: Path, keyring: Keyring) -> None:
    # The adoption shape the README recommends: models keep EncryptedText(purpose).
    class AppEncryptedText(EncryptedText):
        cache_ok = True

        def __init__(self, purpose: str) -> None:
            super().__init__(purpose, keyring=_Holder.get)

    metadata = sa.MetaData()
    table = sa.Table(
        "things",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("secret", AppEncryptedText("things.secret")),
    )
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'sub.db'}")
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(table.insert().values(id=1, secret="s"))
        connection.execute(table.insert().values(id=2, secret="s"))
        assert connection.scalars(sa.select(table.c.secret)).all() == ["s", "s"]
        raw = connection.exec_driver_sql("SELECT secret FROM things").scalars().all()
    engine.dispose()
    assert all(keyring.decrypt(value, "things.secret") == "s" for value in raw)
    assert encrypted_columns(metadata) == {"things": {"secret": "things.secret"}}


@pytest.mark.parametrize("purpose", ["", None])
def test_an_encrypted_column_needs_a_purpose(purpose: object) -> None:
    with pytest.raises(ValueError):
        EncryptedText(purpose, keyring=_Holder.get)  # type: ignore[arg-type]


def test_encrypted_columns_lists_each_column_with_the_purpose_it_writes() -> None:
    assert encrypted_columns(Base.metadata) == COLUMNS
    assert encrypted_columns(Base.metadata, types=()) == {}
    renamed = sa.MetaData()
    sa.Table(
        "credentials",
        renamed,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("secret", EncryptedText("legacy.secret_name", keyring=_Holder.get)),
    )
    assert encrypted_columns(renamed) == {"credentials": {"secret": "legacy.secret_name"}}


# -- transforms ---------------------------------------------------------------


def test_legacy_plaintext_is_encrypted_in_place(engine: sa.Engine, keyring: Keyring) -> None:
    with engine.begin() as connection:
        _insert_plaintext(connection, 250)
        # Envelope-shaped plaintext is still plaintext at the legacy revision.
        connection.exec_driver_sql(
            "UPDATE accounts SET password = ? WHERE id = 7",
            (f"steaminator:enc:v1:{keyring.active}:AAAA",),
        )
        count = transform_secret_rows(
            connection, keyring, {"accounts": COLUMNS["accounts"]}, legacy_plaintext=True
        )
    assert count == 250 + 83
    with Session(engine) as session:
        accounts = {a.id: a for a in session.scalars(sa.select(Account))}
    assert accounts[1].password == "pw-1" and accounts[3].token == "tok-3"
    assert accounts[7].password == f"steaminator:enc:v1:{keyring.active}:AAAA"
    assert accounts[250].password == "pw-250" and accounts[250].token is None


def test_verify_refuses_plaintext_and_writes_nothing(engine: sa.Engine, keyring: Keyring) -> None:
    with engine.begin() as connection:
        _insert_plaintext(connection, 3)
    with engine.begin() as connection, pytest.raises(SecretStorageError):
        transform_secret_rows(connection, keyring, COLUMNS, verify_only=True)
    with pytest.raises(ValueError):
        with engine.begin() as connection:
            transform_secret_rows(
                connection, keyring, COLUMNS, legacy_plaintext=True, verify_only=True
            )


def test_rotation_re_encrypts_only_what_is_not_under_the_active_key(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add_all([Account(id=i, login=f"u{i}", password=f"pw{i}") for i in range(1, 4)])
        session.commit()
    rotated = keyring.with_new_active_key()
    _Holder.keyring = rotated
    with Session(engine) as session:
        session.add(Account(id=4, login="u4", password="pw4"))
        session.commit()
    with engine.connect() as connection:
        before = [row[2] for row in _raw(connection, "accounts")]

    with engine.begin() as connection:
        assert transform_secret_rows(connection, rotated, COLUMNS, verify_only=True) == 4
    with engine.connect() as connection:
        assert [row[2] for row in _raw(connection, "accounts")] == before

    with engine.begin() as connection:
        assert transform_secret_rows(connection, rotated, COLUMNS) == 4
    with engine.connect() as connection:
        after = [row[2] for row in _raw(connection, "accounts")]
    assert after[3] == before[3]  # already under the active key: untouched
    assert all(rotated.is_active(value) for value in after)
    assert all(old != new for old, new in zip(before[:3], after[:3]))
    with Session(engine) as session:
        assert [a.password for a in session.scalars(sa.select(Account).order_by(Account.id))] == [
            "pw1", "pw2", "pw3", "pw4"
        ]


def test_a_value_from_a_foreign_keyring_stops_the_transform(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add(Account(id=1, login="a", password="pw"))
        session.commit()
    with engine.begin() as connection, pytest.raises(SecretStorageError):
        transform_secret_rows(connection, Keyring.generate(STEAM), COLUMNS)


def _digest_check(keyring: Keyring):
    """Steaminator's proxy rule, written against the kit's cell hook."""

    def check(cell: SecretCell) -> dict[str, str] | None:
        if cell.purpose != "proxies.url":
            return None
        expected = keyring.lookup_digest(cell.plaintext, domain=PROXY_DOMAIN)
        if cell.legacy_plaintext:
            return {"url_digest": expected}
        stored = cell.connection.scalar(
            sa.select(cell.table.c.url_digest).where(cell.table.c.id == cell.row_id)
        )
        if stored != expected:
            raise SecretStorageError("Encrypted proxy lookup index is invalid")
        return None

    return check


def test_a_cell_check_can_write_a_lookup_digest_and_later_verify_it(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO proxies (id, url) VALUES (1, 'socks5://h:1')")
        transform_secret_rows(
            connection, keyring, COLUMNS, legacy_plaintext=True, check_cell=_digest_check(keyring)
        )
    with engine.connect() as connection:
        (_, url, digest) = _raw(connection, "proxies")[0]
    assert digest == keyring.lookup_digest("socks5://h:1", domain=PROXY_DOMAIN)
    assert keyring.decrypt(url, "proxies.url") == "socks5://h:1"

    with engine.begin() as connection:
        assert transform_secret_rows(
            connection, keyring, COLUMNS, verify_only=True, check_cell=_digest_check(keyring)
        ) == 1
        connection.exec_driver_sql("UPDATE proxies SET url_digest = 'stale'")
        with pytest.raises(SecretStorageError, match="lookup index"):
            transform_secret_rows(
                connection, keyring, COLUMNS, verify_only=True, check_cell=_digest_check(keyring)
            )


def test_verify_only_never_writes_what_a_cell_check_returns(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add(Proxy(id=1, url="socks5://h:1", url_digest="kept"))
        session.commit()
    with engine.begin() as connection:
        transform_secret_rows(
            connection,
            keyring,
            COLUMNS,
            verify_only=True,
            check_cell=lambda cell: {"url_digest": "overwritten"},
        )
    with engine.connect() as connection:
        assert _raw(connection, "proxies")[0][2] == "kept"


def test_lock_secret_tables_is_a_no_op_off_postgresql(engine: sa.Engine) -> None:
    with engine.begin() as connection:
        lock_secret_tables(connection, COLUMNS)
        lock_secret_tables(connection, {})


# -- the startup sample -------------------------------------------------------


def test_the_sample_reads_the_oldest_and_newest_cell_of_each_column(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add_all([Account(id=i, login=f"u{i}", password=f"p{i}", token="t" if i == 5 else None) for i in range(1, 11)])
        session.commit()
    with engine.begin() as connection:
        # A corrupt middle row is outside the sample; the full check finds it.
        connection.exec_driver_sql("UPDATE accounts SET password = 'plain' WHERE id = 5")
        assert verify_keyring_sample(connection, keyring, COLUMNS) == 2 + 2
        with pytest.raises(SecretStorageError):
            transform_secret_rows(connection, keyring, COLUMNS, verify_only=True)


def test_the_sample_refuses_another_installations_keyring(
    engine: sa.Engine, keyring: Keyring
) -> None:
    with Session(engine) as session:
        session.add(Account(id=1, login="a", password="p"))
        session.commit()
    with engine.connect() as connection, pytest.raises(
        SecretStorageError, match="cannot decrypt this database"
    ):
        verify_keyring_sample(connection, Keyring.generate(STEAM), COLUMNS)


def test_the_sample_skips_tables_and_columns_the_database_does_not_have_yet(
    engine: sa.Engine, keyring: Keyring
) -> None:
    columns = {
        **COLUMNS,
        "later_table": {"secret": "later_table.secret"},
        "accounts": {**COLUMNS["accounts"], "later_column": "accounts.later_column"},
    }
    with engine.connect() as connection:
        assert verify_keyring_sample(connection, keyring, columns) == 0


def test_the_sample_runs_the_cell_check(engine: sa.Engine, keyring: Keyring) -> None:
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO proxies (id, url) VALUES (1, 'socks5://h:1')")
        transform_secret_rows(
            connection, keyring, COLUMNS, legacy_plaintext=True, check_cell=_digest_check(keyring)
        )
        connection.exec_driver_sql("UPDATE proxies SET url_digest = 'stale'")
        with pytest.raises(SecretStorageError, match="lookup index"):
            verify_keyring_sample(connection, keyring, COLUMNS, check_cell=_digest_check(keyring))


# -- the revision gate and keyring provisioning -------------------------------


def _scripts(tmp_path: Path) -> ScriptDirectory:
    """r1 (plaintext) -> r2 (encrypts) -> r3."""

    location = tmp_path / "migrations"
    versions = location / "versions"
    versions.mkdir(parents=True)
    for revision, down in (("r1", None), ("r2", "r1"), ("r3", "r2")):
        (versions / f"{revision}.py").write_text(
            f"revision = {revision!r}\ndown_revision = {down!r}\n"
            "branch_labels = None\ndepends_on = None\n"
            "def upgrade():\n    pass\ndef downgrade():\n    pass\n"
        )
    return ScriptDirectory(str(location))


def _stamp(connection: sa.Connection, *revisions: str, table: str = "alembic_version") -> None:
    connection.exec_driver_sql(f"CREATE TABLE {table} (version_num VARCHAR(32) NOT NULL)")
    for revision in revisions:
        connection.exec_driver_sql(f"INSERT INTO {table} VALUES (?)", (revision,))


@pytest.mark.parametrize(
    ("stamps", "reached"),
    [((), False), (("r1",), False), (("r2",), True), (("r3",), True), (("zz",), False), (("r3", "r1"), False)],
)
def test_the_encryption_revision_gate(
    tmp_path: Path, engine: sa.Engine, stamps: tuple[str, ...], reached: bool
) -> None:
    scripts = _scripts(tmp_path)
    with engine.begin() as connection:
        if stamps:
            _stamp(connection, *stamps)
        assert encryption_revision_reached(connection, scripts, encryption_revision="r2") is reached


def test_the_gate_reads_a_configured_version_table(tmp_path: Path, engine: sa.Engine) -> None:
    scripts = _scripts(tmp_path)
    with engine.begin() as connection:
        _stamp(connection, "r3", table="mail_versions")
        assert not encryption_revision_reached(connection, scripts, encryption_revision="r2")
        assert encryption_revision_reached(
            connection, scripts, encryption_revision="r2", version_table="mail_versions"
        )


def _ensure(
    connection: sa.Connection,
    scripts: ScriptDirectory,
    path: Path,
    verified: list,
    version_table: str = "alembic_version",
) -> bool:
    return ensure_database_keyring(
        connection,
        scripts,
        path,
        STEAM,
        encryption_revision="r2",
        verify=lambda conn, ring: verified.append(ring.active),
        version_table=version_table,
    )


def test_a_missing_keyring_is_created_for_an_empty_database(tmp_path: Path) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keys" / "keyring.json"
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    with engine.begin() as connection:
        assert _ensure(connection, scripts, path, []) is True
    engine.dispose()
    assert read_keyring(path, STEAM).lookup_key is not None


def test_a_missing_keyring_is_created_before_the_encryption_revision(
    tmp_path: Path, engine: sa.Engine
) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    with engine.begin() as connection:
        _stamp(connection, "r1")
        assert _ensure(connection, scripts, path, []) is True


@pytest.mark.parametrize(
    ("stamps", "message"),
    [
        (("r2",), "restore the original keyring"),
        (("r3",), "restore the original keyring"),
        (None, "unstamped non-empty database"),
        (("zz",), "unknown or ambiguous"),
        (("r1", "r3"), "unknown or ambiguous"),
    ],
)
def test_a_missing_keyring_is_never_replaced_for_a_database_that_may_be_encrypted(
    tmp_path: Path, engine: sa.Engine, stamps: tuple[str, ...] | None, message: str
) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    with engine.begin() as connection:
        if stamps is not None:
            _stamp(connection, *stamps)
        with pytest.raises(SecretStorageError, match=message):
            _ensure(connection, scripts, path, [])
    assert not path.exists()


def test_provisioning_needs_a_known_boundary_and_one_head(tmp_path: Path) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, pytest.raises(SecretStorageError, match="boundary"):
        ensure_database_keyring(
            connection, scripts, path, STEAM, encryption_revision="r9", verify=lambda c, k: None
        )
    (tmp_path / "migrations" / "versions" / "r4.py").write_text(
        "revision = 'r4'\ndown_revision = 'r2'\nbranch_labels = None\ndepends_on = None\n"
    )
    with engine.begin() as connection, pytest.raises(SecretStorageError, match="ambiguous"):
        _ensure(connection, ScriptDirectory(str(tmp_path / "migrations")), path, [])
    engine.dispose()
    assert not path.exists()


@pytest.mark.parametrize(("stamp", "verified"), [("r1", False), ("r2", True), ("r3", True)])
def test_an_existing_keyring_is_verified_once_the_database_is_encrypted(
    tmp_path: Path, engine: sa.Engine, stamp: str, verified: bool
) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    before = path.read_bytes()
    calls: list[str] = []
    with engine.begin() as connection:
        _stamp(connection, stamp)
        assert _ensure(connection, scripts, path, calls) is False
    assert calls == ([read_keyring(path, STEAM).active] if verified else [])
    assert path.read_bytes() == before


def test_provisioning_reads_a_configured_version_table(tmp_path: Path, engine: sa.Engine) -> None:
    # Mailinator's ALEMBIC_VERSION_TABLE: the stamp lives in mail_versions.
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    with engine.begin() as connection:
        _stamp(connection, "r1", table="mail_versions")
        with pytest.raises(SecretStorageError, match="unstamped"):
            _ensure(connection, scripts, path, [])
        assert _ensure(connection, scripts, path, [], version_table="mail_versions") is True


def test_an_existing_keyring_is_verified_through_a_configured_version_table(
    tmp_path: Path, engine: sa.Engine
) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    calls: list[str] = []
    with engine.begin() as connection:
        _stamp(connection, "r3", table="mail_versions")
        assert _ensure(connection, scripts, path, calls) is False
        assert calls == []
        assert _ensure(connection, scripts, path, calls, version_table="mail_versions") is False
    assert calls == [read_keyring(path, STEAM).active]


def test_a_failed_verification_refuses_the_start(
    tmp_path: Path, engine: sa.Engine, keyring: Keyring
) -> None:
    scripts, path = _scripts(tmp_path), tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    with Session(engine) as session:
        _Holder.keyring = Keyring.generate(STEAM)  # another installation wrote this row
        session.add(Account(id=1, login="a", password="p"))
        session.commit()
    with engine.begin() as connection:
        _stamp(connection, "r3")
        with pytest.raises(SecretStorageError, match="cannot decrypt this database"):
            ensure_database_keyring(
                connection,
                scripts,
                path,
                STEAM,
                encryption_revision="r2",
                verify=lambda conn, ring: verify_keyring_sample(conn, ring, COLUMNS),
            )


# -- the command --------------------------------------------------------------


def _command(tmp_path: Path, path: Path, *argv: str, url: str | None = None) -> int:
    return run_secret_storage_command(
        list(argv),
        keyring_path=lambda: path,
        storage_format=STEAM,
        database_url=lambda: url or f"sqlite:///{tmp_path / 'app.db'}",
        columns=lambda: encrypted_columns(Base.metadata),
    )


def test_the_command_rotates_re_encrypts_and_verifies(
    tmp_path: Path, engine: sa.Engine, keyring: Keyring, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    first = read_keyring(path, STEAM)
    _Holder.keyring = first
    with Session(engine) as session:
        session.add_all([Account(id=1, login="a", password="p1", token="t1"), Proxy(id=1, url="u")])
        session.commit()

    assert _command(tmp_path, path, "add-key", "--offline") == 0
    second = read_keyring(path, STEAM)
    assert second.active != first.active and set(first.keys) < set(second.keys)
    assert _command(tmp_path, path, "verify") == 0
    assert "authenticated: 3" in capsys.readouterr().out
    assert _command(tmp_path, path, "reencrypt", "--offline") == 0
    with engine.connect() as connection:
        stored = [_raw(connection, "accounts")[0][2], _raw(connection, "proxies")[0][1]]
    assert all(second.is_active(value) for value in stored)


@pytest.mark.parametrize("action", ["add-key", "reencrypt"])
def test_writing_actions_require_offline(tmp_path: Path, action: str) -> None:
    with pytest.raises(SystemExit) as caught:
        _command(tmp_path, tmp_path / "keyring.json", action)
    assert caught.value.code == 2


def test_a_failed_command_prints_no_value_url_or_driver_error(
    tmp_path: Path, engine: sa.Engine, keyring: Keyring, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO accounts (id, login, password) VALUES (1, 'a', 'plaintext-hunter2')"
        )
    url = f"sqlite:///{tmp_path / 'app.db'}?password-in-url=s3cret"
    assert _command(tmp_path, path, "verify", url=url) == 1
    output = capsys.readouterr()
    assert "Secret storage operation failed" in output.out
    for leaked in ("hunter2", "s3cret", str(tmp_path)):
        assert leaked not in output.out + output.err


def test_a_failed_command_prints_nothing_from_the_exception(
    tmp_path: Path, engine: sa.Engine, keyring: Keyring, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, STEAM)
    _Holder.keyring = read_keyring(path, STEAM)
    with Session(engine) as session:
        session.add(Account(id=1, login="a", password="hunter2"))
        session.commit()

    def leaky(cell: SecretCell) -> None:
        raise ValueError(f"rule failed for {cell.plaintext}")

    status = run_secret_storage_command(
        ["verify"],
        keyring_path=lambda: path,
        storage_format=STEAM,
        database_url=lambda: f"sqlite:///{tmp_path / 'app.db'}",
        columns=lambda: COLUMNS,
        check_cell=leaky,
    )
    output = capsys.readouterr()
    assert status == 1 and "hunter2" not in output.out + output.err


def test_the_command_refuses_an_unsafe_keyring_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keyring.json"
    write_keyring_file(path, Keyring.generate(STEAM))
    os.chmod(path, 0o644)
    before = path.read_bytes()
    assert _command(tmp_path, path, "add-key", "--offline") == 1
    assert path.read_bytes() == before


# -- tables keyed by another column -------------------------------------------

NTFY_COLUMNS = {"notification_settings": {"ntfy_token": "notifications.ntfy_token"}}


def _keyed_by_user(tmp_path: Path, rows: int) -> sa.Engine:
    # The kit's own notification_settings is keyed by user_id, without an id.
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'keyed.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE notification_settings "
            "(user_id VARCHAR(36) PRIMARY KEY, ntfy_url TEXT, ntfy_token TEXT)"
        )
        for index in range(rows):
            connection.exec_driver_sql(
                "INSERT INTO notification_settings VALUES (?, ?, ?)",
                (f"user-{index:04d}", "https://ntfy.sh/t", None if index % 4 == 0 else f"tk-{index}"),
            )
    return engine


def test_a_table_keyed_by_another_column_is_encrypted_verified_and_sampled(
    tmp_path: Path, keyring: Keyring
) -> None:
    engine = _keyed_by_user(tmp_path, 250)  # more than two batches
    tokens = sum(1 for index in range(250) if index % 4)
    try:
        with engine.begin() as connection:
            assert transform_secret_rows(connection, keyring, NTFY_COLUMNS, legacy_plaintext=True) == tokens
        with engine.begin() as connection:
            stored = connection.exec_driver_sql(
                "SELECT user_id, ntfy_token FROM notification_settings ORDER BY user_id"
            ).all()
            assert transform_secret_rows(connection, keyring, NTFY_COLUMNS, verify_only=True) == tokens
            assert verify_keyring_sample(connection, keyring, NTFY_COLUMNS) == 2
    finally:
        engine.dispose()
    for user_id, token in stored:
        index = int(user_id.removeprefix("user-"))
        if index % 4 == 0:
            assert token is None
        else:
            assert not token.startswith("tk-")
            assert keyring.decrypt(token, "notifications.ntfy_token") == f"tk-{index}"


def test_a_table_without_a_single_column_key_is_refused(tmp_path: Path, keyring: Keyring) -> None:
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'pair.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE pairs (a INTEGER, b INTEGER, secret TEXT, PRIMARY KEY (a, b))"
        )
        connection.exec_driver_sql("INSERT INTO pairs VALUES (1, 2, 'x')")
    try:
        with engine.begin() as connection, pytest.raises(SecretStorageError, match="primary key"):
            transform_secret_rows(connection, keyring, {"pairs": {"secret": "p"}}, legacy_plaintext=True)
    finally:
        engine.dispose()
