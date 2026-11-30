"""``postgres_schema_database`` and :class:`ScratchDatabases`: each test gets
a database of its own with the application's schema, copied from a template
built once, and every database is gone when the session ends. Skipped
without ``INATOR_TEST_POSTGRES_URL``; CI's PostgreSQL job runs it."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from inator_backend_kit.testing import ScratchDatabases, metadata_schema_builder

pytest_plugins = ["inator_backend_kit.testing"]

metadata = sa.MetaData()
notes = sa.Table(
    "notes",
    metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("body", sa.Text, nullable=False),
)
builds: list[str] = []
_build = metadata_schema_builder(metadata)


def _counting_build(database_url: str) -> None:
    builds.append(database_url)
    _build(database_url)


@pytest.fixture(scope="session")
def postgres_schema_builder():
    return _counting_build


def _sync(url: str) -> sa.Engine:
    return sa.create_engine(
        make_url(url).set(drivername="postgresql+psycopg2"), poolclass=sa.pool.NullPool
    )


def _scalar(url: str, statement: str, **parameters) -> object:
    engine = _sync(url)
    try:
        with engine.connect() as connection:
            return connection.scalar(sa.text(statement), parameters)
    finally:
        engine.dispose()


def _execute(url: str, statement: str) -> None:
    engine = _sync(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text(statement))
    finally:
        engine.dispose()


def _databases(server: str, names: list[str]) -> int:
    return int(
        _scalar(
            make_url(server).set(database="postgres").render_as_string(hide_password=False),
            "SELECT count(*) FROM pg_database WHERE datname = ANY(:names)",
            names=names,
        )
    )


_seen: list[str] = []


@pytest.mark.parametrize("round_", [1, 2, 3])
def test_each_test_gets_the_schema_with_nothing_in_it(
    postgres_schema_database: str, round_: int
) -> None:
    rows = _scalar(postgres_schema_database, "SELECT count(*) FROM notes")
    extra = _scalar(
        postgres_schema_database,
        "SELECT count(*) FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'notes'",
    )
    # What one test leaves behind, rows and schema changes alike, must not
    # reach the next.
    _execute(postgres_schema_database, "INSERT INTO notes (body) VALUES ('left behind')")
    _execute(postgres_schema_database, "CREATE TABLE left_behind (id int)")
    _execute(postgres_schema_database, "ALTER TABLE notes ADD COLUMN extra int")

    assert rows == 0
    assert extra == 0
    assert _scalar(
        postgres_schema_database,
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'notes'",
    ) == 3
    name = make_url(postgres_schema_database).database
    assert name not in _seen
    _seen.append(name)


def test_the_session_template_serves_every_test(postgres_schema_database: str) -> None:
    assert _scalar(postgres_schema_database, "SELECT count(*) FROM notes") == 0
    assert len(builds) == 1


def test_a_schema_is_built_once_however_many_copies(postgres_url: str) -> None:
    made: list[str] = []

    def counting(database_url: str) -> None:
        made.append(database_url)
        _build(database_url)

    databases = ScratchDatabases(postgres_url)
    try:
        copies = [databases.create(counting) for _ in range(3)]
        for copy in copies:
            databases.discard(copy)
    finally:
        databases.close()

    assert len(made) == 1
    assert len(set(copies)) == 3


def test_a_builder_that_keeps_a_connection_open_still_gives_copies(
    postgres_url: str,
) -> None:
    # An application's builder on a pooled engine it never disposes leaves a
    # connection to the template open; copying a database someone is
    # connected to fails with "being accessed by other users".
    kept: list[tuple[sa.Engine, sa.Connection]] = []

    def leaky(database_url: str) -> None:
        _build(database_url)
        engine = _sync(database_url)
        connection = engine.connect()
        connection.execute(sa.text("SELECT 1"))
        kept.append((engine, connection))

    databases = ScratchDatabases(postgres_url)
    try:
        copy = databases.create(leaky)
        assert _scalar(copy, "SELECT count(*) FROM notes") == 0
        databases.discard(copy)
    finally:
        databases.close()
        for engine, connection in kept:
            try:
                connection.close()
            except sa.exc.DBAPIError:
                pass  # the template's connections were ended
            engine.dispose()


def test_an_empty_database_is_empty_beside_a_schema_template(
    postgres_schema_database: str, postgres_database: str
) -> None:
    assert _scalar(
        postgres_database, "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'"
    ) == 0
    assert _scalar(postgres_schema_database, "SELECT count(*) FROM notes") == 0


def test_every_database_and_template_is_dropped_by_close(postgres_url: str) -> None:
    databases = ScratchDatabases(postgres_url, backlog=1)
    made = [databases.create(_build) for _ in range(3)] + [databases.create()]
    names = [make_url(url).database for url in made]
    templates = [databases.template(_build), databases.template()]
    for url in made:
        databases.discard(url)
    databases.close()

    assert _databases(postgres_url, names + templates) == 0


def test_a_database_cannot_open_its_template(postgres_url: str) -> None:
    databases = ScratchDatabases(postgres_url)
    try:
        template = databases.template(_build)
        url = make_url(postgres_url).set(database=template).render_as_string(
            hide_password=False
        )
        # A connection to a template would make every later copy fail with
        # "source database is being accessed by other users".
        with pytest.raises(sa.exc.OperationalError, match="not currently accepting"):
            _scalar(url, "SELECT 1")
        copy = databases.create(_build)
        assert _scalar(copy, "SELECT count(*) FROM notes") == 0
        databases.discard(copy)
    finally:
        databases.close()


def test_a_failing_builder_leaves_no_template_behind(postgres_url: str) -> None:
    made: list[str] = []

    def broken(database_url: str) -> None:
        made.append(make_url(database_url).database)
        raise RuntimeError("no schema today")

    databases = ScratchDatabases(postgres_url)
    try:
        with pytest.raises(RuntimeError, match="no schema today"):
            databases.create(broken)
    finally:
        databases.close()

    assert len(made) == 1
    assert _databases(postgres_url, made) == 0


def _not_plain(postgres_url: str, name: str) -> str:
    return make_url(postgres_url).set(database=name).render_as_string(hide_password=False)


def test_a_failed_drop_is_reported_when_the_session_closes(postgres_url: str) -> None:
    databases = ScratchDatabases(postgres_url)
    databases.discard(_not_plain(postgres_url, "Not Plain"))
    with pytest.raises(ValueError, match="plain lowercase"):
        databases.close()


def test_every_failed_drop_is_reported(postgres_url: str) -> None:
    databases = ScratchDatabases(postgres_url)
    databases.discard(_not_plain(postgres_url, "Not Plain"))
    databases.discard(_not_plain(postgres_url, "Also Not"))
    with pytest.raises(BaseExceptionGroup, match="2 scratch databases") as raised:
        databases.close()
    assert len(raised.value.exceptions) == 2
