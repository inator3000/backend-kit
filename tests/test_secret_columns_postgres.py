"""PostgreSQL proof of `EncryptedText` and the secret-storage transforms.

Steaminator and Mailinator run their encrypted columns, the offline rotation
(which locks the tables) and the read-only verification on PostgreSQL; this
runs the kit's versions there. Skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL; asyncpg
and psycopg2 are in the locked ``test`` extra::

    INATOR_BACKEND_KIT_TEST_POSTGRES_URL=postgresql+asyncpg://postgres:release-gate@127.0.0.1:5432/postgres \\
        uv run --extra test pytest tests/test_secret_columns_postgres.py

Each test works in its own schema and drops it. In CI the
``postgres-release-gate`` job sets the URL and fails if the test is skipped.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.secret_columns import (
    EncryptedText,
    SecretCell,
    encrypted_columns,
    lock_secret_tables,
    run_secret_storage_command,
    transform_secret_rows,
    verify_keyring_sample,
)
from inator_backend_kit.secret_storage import (
    Keyring,
    SecretStorageFormat,
    initialize_keyring_file,
    read_keyring,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
    ),
    pytest.mark.asyncio,
]

MAIL = SecretStorageFormat("mailinator:enc:v1:")


class _Holder:
    keyring: Keyring = Keyring.generate(MAIL)

    @classmethod
    def get(cls) -> Keyring:
        return cls.keyring


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(primary_key=True)
    password: Mapped[str] = mapped_column(
        EncryptedText("accounts.password", keyring=_Holder.get)
    )
    token: Mapped[str | None] = mapped_column(
        EncryptedText("accounts.token", keyring=_Holder.get)
    )


COLUMNS = encrypted_columns(Base.metadata)


@pytest_asyncio.fixture
async def schema() -> AsyncIterator[str]:
    name = f"kit_secret_{uuid.uuid4().hex[:12]}"
    engine = create_async_engine(POSTGRES_URL)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'CREATE SCHEMA "{name}"')
        yield name
    finally:
        async with engine.begin() as connection:
            await connection.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
        await engine.dispose()


@pytest_asyncio.fixture
async def engine(schema: str) -> AsyncIterator[AsyncEngine]:
    _Holder.keyring = Keyring.generate(MAIL)
    engine = create_async_engine(
        POSTGRES_URL, connect_args={"server_settings": {"search_path": schema}}
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield engine
    finally:
        await engine.dispose()


async def _raw(engine: AsyncEngine) -> list[tuple]:
    async with engine.connect() as connection:
        result = await connection.exec_driver_sql(
            "SELECT id, password, token FROM accounts ORDER BY id"
        )
        return [tuple(row) for row in result]


async def test_encrypted_text_round_trips_through_asyncpg(engine: AsyncEngine) -> None:
    keyring = _Holder.keyring
    async with AsyncSession(engine) as session:
        session.add_all([Account(id=1, password="pw ✓", token=None), Account(id=2, password="x", token="t")])
        await session.commit()

    rows = await _raw(engine)
    assert rows[0][2] is None
    assert rows[0][1].startswith(f"mailinator:enc:v1:{keyring.active}:")
    assert keyring.decrypt(rows[0][1], "accounts.password") == "pw ✓"
    async with AsyncSession(engine) as session:
        account = await session.get(Account, 1)
        assert account is not None and (account.password, account.token) == ("pw ✓", None)
        null_ids = await session.scalars(sa.select(Account.id).where(Account.token.is_(None)))
        assert null_ids.all() == [1]
    with pytest.raises(ValueError, match="only NULL predicates"):
        sa.select(Account).where(Account.password == "pw ✓")


async def test_legacy_encryption_then_locked_rotation(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            "INSERT INTO accounts (id, password, token) "
            "SELECT i, 'pw-' || i, CASE WHEN i % 2 = 0 THEN 'tok-' || i END "
            "FROM generate_series(1, 205) AS i"
        )
        count = await connection.run_sync(
            lambda sync: transform_secret_rows(
                sync, _Holder.keyring, COLUMNS, legacy_plaintext=True
            )
        )
    assert count == 205 + 102

    rotated = _Holder.keyring.with_new_active_key()
    async with engine.begin() as connection:

        def rotate(sync: sa.Connection) -> int:
            lock_secret_tables(sync, COLUMNS)
            return transform_secret_rows(sync, rotated, COLUMNS)

        assert await connection.run_sync(rotate) == 307
    rows = await _raw(engine)
    assert all(rotated.is_active(password) for _, password, _ in rows)
    assert rotated.decrypt(rows[-1][1], "accounts.password") == "pw-205"
    async with engine.connect() as connection:
        assert await connection.run_sync(
            lambda sync: verify_keyring_sample(sync, rotated, COLUMNS)
        ) == 4


async def test_lock_secret_tables_fences_other_readers(engine: AsyncEngine) -> None:
    async with engine.connect() as holder, engine.connect() as other:
        await holder.begin()
        await holder.run_sync(lambda sync: lock_secret_tables(sync, COLUMNS))
        await other.begin()
        await other.exec_driver_sql("SET LOCAL lock_timeout = '200ms'")
        with pytest.raises(DBAPIError, match="lock timeout"):
            await other.exec_driver_sql("SELECT count(*) FROM accounts")
        await other.rollback()
        await holder.rollback()


async def test_the_command_verifies_read_only_and_re_encrypts(
    engine: AsyncEngine, schema: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "keyring.json"
    initialize_keyring_file(path, MAIL)
    _Holder.keyring = read_keyring(path, MAIL)
    async with AsyncSession(engine) as session:
        session.add_all([Account(id=1, password="a", token="b"), Account(id=2, password="c")])
        await session.commit()
    # libpq options reach psycopg2, which the command uses for its sync engine.
    url = f"{POSTGRES_URL}?options={quote(f'-csearch_path={schema}')}"

    locks: list[int] = []

    def observe(cell: SecretCell) -> None:
        # Seen from inside the command's own transaction.
        locks.append(
            cell.connection.scalar(
                sa.text(
                    "SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() "
                    "AND relation = 'accounts'::regclass AND mode = 'AccessExclusiveLock'"
                )
            )
        )

    def write_during_verify(cell: SecretCell) -> None:
        cell.connection.execute(sa.update(cell.table).values(token=None))

    def command(*argv: str, check_cell=None) -> int:
        return run_secret_storage_command(
            list(argv),
            keyring_path=lambda: path,
            storage_format=MAIL,
            database_url=lambda: url,
            columns=lambda: COLUMNS,
            check_cell=check_cell,
        )

    assert command("verify", check_cell=observe) == 0
    assert "authenticated: 3" in capsys.readouterr().out
    assert set(locks) == {0}
    assert command("verify", check_cell=write_during_verify) == 1  # read-only
    assert command("add-key", "--offline") == 0
    locks.clear()
    assert command("reencrypt", "--offline", check_cell=observe) == 0
    assert set(locks) == {1}
    rotated = read_keyring(path, MAIL)
    assert all(rotated.is_active(password) for _, password, _ in await _raw(engine))
    async with engine.begin() as connection:
        await connection.exec_driver_sql("UPDATE accounts SET token = 'plain' WHERE id = 2")
    assert command("verify") == 1
    assert "plain" not in capsys.readouterr().out


async def test_a_table_keyed_by_user_id_is_encrypted_and_sampled(engine: AsyncEngine) -> None:
    # The kit's notification_settings has user_id, not id, as its key.
    columns = {"notification_settings": {"ntfy_token": "notifications.ntfy_token"}}
    async with engine.begin() as connection:
        await connection.exec_driver_sql(
            "CREATE TABLE notification_settings (user_id uuid PRIMARY KEY, ntfy_token text)"
        )
        await connection.exec_driver_sql(
            "INSERT INTO notification_settings "
            "SELECT gen_random_uuid(), CASE WHEN i % 3 = 0 THEN NULL ELSE 'tok-' || i END "
            "FROM generate_series(1, 230) AS i"
        )
        count = await connection.run_sync(
            lambda sync: transform_secret_rows(
                sync, _Holder.keyring, columns, legacy_plaintext=True
            )
        )
        assert count == 230 - 76
        # A start-up verification authenticates every encrypted cell.
        assert await connection.run_sync(
            lambda sync: transform_secret_rows(sync, _Holder.keyring, columns, verify_only=True)
        ) == count
        assert await connection.run_sync(
            lambda sync: verify_keyring_sample(sync, _Holder.keyring, columns)
        ) == 2
        tokens = (
            await connection.exec_driver_sql(
                "SELECT ntfy_token FROM notification_settings WHERE ntfy_token IS NOT NULL"
            )
        ).scalars().all()
    assert len(tokens) == count
    decrypted = {_Holder.keyring.decrypt(token, "notifications.ntfy_token") for token in tokens}
    assert decrypted == {f"tok-{i}" for i in range(1, 231) if i % 3}
