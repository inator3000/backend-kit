"""PostgreSQL proof that an ASCII-only database is refused, by name, up front.

``lower()`` follows the database's character type, so only a real server
shows the difference. Each test creates its databases from ``template0``
with an explicit locale, which makes the outcome the same on a server whose
own default is ``C`` and on one whose default folds Unicode.

The tests are skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
postgresql+asyncpg URL whose role may CREATE DATABASE and
INATOR_KIT_RELEASE_GATE_DATABASE_URL names the same server for the release
gate. In CI the ``postgres-release-gate`` job sets both and fails if a test
is skipped.
"""

from __future__ import annotations

import os
import secrets
import textwrap
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from inator_backend_kit import (
    AlembicMigrationRuntime,
    MigrationRuntimeConfig,
    PostgresReleaseGate,
    ReleaseGateError,
    ReleaseScenario,
    Step,
    Upgrade,
    release_gate_harness,
    unicode_case_folding_problem,
)
from inator_backend_kit.database_locale import unicode_character_type_problem
from inator_backend_kit.migrations import resolve_sync_database_url

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")
GATE_URL = os.environ.get("INATOR_KIT_RELEASE_GATE_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not (POSTGRES_URL and GATE_URL),
    reason=(
        "INATOR_BACKEND_KIT_TEST_POSTGRES_URL and "
        "INATOR_KIT_RELEASE_GATE_DATABASE_URL are not both set"
    ),
)

# What `initdb --no-locale` and `--locale=C` give every database.
ASCII_ONLY = "ENCODING 'UTF8' LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C'"
# Bytes without an encoding: what `initdb --no-locale` gives without `-E`.
SQL_ASCII = "ENCODING 'SQL_ASCII' LOCALE_PROVIDER libc LC_COLLATE 'C' LC_CTYPE 'C'"
UNICODE = "ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8'"
# The builtin provider has an ASCII-only locale too.
BUILTIN_ASCII_ONLY = "ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C'"
# lower() folds Unicode, but the libc character type is still C: what a
# builtin C.UTF-8 database inherits on a cluster initialised with C.
C_CTYPE = (
    "ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' "
    "LC_COLLATE 'C' LC_CTYPE 'C'"
)
UNICODE_CTYPE = (
    "ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' "
    "LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8'"
)

CreateDatabase = Callable[[str], sa.URL]


@pytest.fixture
def create_database() -> Iterator[CreateDatabase]:
    server_url = resolve_sync_database_url(POSTGRES_URL)
    server = sa.create_engine(server_url, isolation_level="AUTOCOMMIT")
    created: list[str] = []

    def create(locale: str) -> sa.URL:
        name = f"locale_check_{secrets.token_hex(6)}"
        created.append(name)
        with server.connect() as connection:
            connection.execute(
                sa.text(f'CREATE DATABASE "{name}" TEMPLATE template0 {locale}')
            )
        return server_url.set(database=name)

    try:
        yield create
    finally:
        with server.connect() as connection:
            for name in created:
                connection.execute(
                    sa.text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
                )
        server.dispose()


def _alembic_project(root: Path) -> Path:
    versions = root / "migrations" / "versions"
    versions.mkdir(parents=True)
    (root / "migrations" / "env.py").write_text(
        textwrap.dedent(
            """
            import os

            import sqlalchemy as sa
            from alembic import context
            from sqlalchemy.engine import make_url

            connection = context.config.attributes.get("connection")
            if connection is None:
                # The release gate runs Alembic as a subprocess.
                url = make_url(os.environ["DATABASE_URL"]).set(
                    drivername="postgresql+psycopg2"
                )
                engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
                with engine.connect() as connection:
                    context.configure(connection=connection)
                    with context.begin_transaction():
                        context.run_migrations()
                engine.dispose()
            else:
                context.configure(connection=connection)
                with context.begin_transaction():
                    context.run_migrations()
            """
        )
    )
    (root / "migrations" / "script.py.mako").write_text("")
    (versions / "0001_people.py").write_text(
        textwrap.dedent(
            """
            from alembic import op

            revision = "0001_people"
            down_revision = None
            branch_labels = None
            depends_on = None

            def upgrade():
                op.execute("CREATE TABLE people (login text NOT NULL)")
                op.execute(
                    "CREATE UNIQUE INDEX uq_people_login_ci ON people (lower(login))"
                )
            """
        )
    )
    ini_path = root / "alembic.ini"
    ini_path.write_text("[alembic]\nscript_location = %(here)s/migrations\n")
    return ini_path


def _runtime(url: sa.URL, root: Path, **options: bool) -> AlembicMigrationRuntime:
    return AlembicMigrationRuntime(
        MigrationRuntimeConfig(
            app_namespace="localetestinator3000",
            database_url=url,
            alembic_ini_path=_alembic_project(root),
        ),
        **options,
    )


def _table_names(url: sa.URL) -> set[str]:
    engine = sa.create_engine(url)
    try:
        with engine.connect() as connection:
            return set(sa.inspect(connection).get_table_names())
    finally:
        engine.dispose()


def _second_spelling_is_refused(url: sa.URL) -> bool:
    """Whether the lower() unique index takes 'änne' for the stored 'Änne'."""

    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("INSERT INTO people VALUES ('Änne')"))
        try:
            with engine.begin() as connection:
                connection.execute(sa.text("INSERT INTO people VALUES ('änne')"))
        except IntegrityError:
            return True
        return False
    finally:
        engine.dispose()


def test_by_default_an_ascii_only_database_is_refused_and_left_untouched(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(ASCII_ONLY)
    # No option: the check is on by default since 1.4.0.
    runtime = _runtime(url, tmp_path)

    with pytest.raises(RuntimeError) as refusal:
        runtime.upgrade()

    message = str(refusal.value)
    assert f'PostgreSQL database "{url.database}" folds case for ASCII letters only' in message
    assert 'locale provider libc, LC_CTYPE "C"' in message
    # How to fix it: a UTF-8 libc locale or an ICU locale.
    assert "LC_CTYPE 'en_US.UTF-8'" in message
    assert "LOCALE_PROVIDER icu" in message
    assert "BUILTIN_LOCALE 'C.UTF-8'" in message
    # How to opt out.
    assert (
        "AlembicMigrationRuntime(..., require_unicode_case_folding=False)" in message
    )
    assert _table_names(url) == set()


def test_the_preflight_refuses_an_ascii_only_database_with_the_same_sentence(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(ASCII_ONLY)
    # A deployed release: migrated before the kit made the check the default.
    _runtime(url, tmp_path / "deployed", require_unicode_case_folding=False).upgrade()
    runtime = _runtime(url, tmp_path / "next")

    with pytest.raises(RuntimeError) as refusal:
        runtime.preflight()
    with pytest.raises(RuntimeError) as upgrade_refusal:
        runtime.upgrade()

    assert 'locale provider libc, LC_CTYPE "C"' in str(refusal.value)
    assert str(upgrade_refusal.value) == str(refusal.value)


def test_a_database_without_an_encoding_is_refused_by_its_encoding(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(SQL_ASCII)

    with pytest.raises(RuntimeError, match="encoding SQL_ASCII"):
        _runtime(url, tmp_path, require_unicode_case_folding=True).preflight()


def test_an_ascii_only_builtin_locale_is_refused_by_its_provider_and_locale(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(BUILTIN_ASCII_ONLY)

    with pytest.raises(
        RuntimeError, match='locale provider builtin, locale "C", LC_CTYPE "[^"]+"\\)'
    ):
        _runtime(url, tmp_path).upgrade()


def test_a_unicode_database_migrates_and_its_index_folds_both_spellings(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(UNICODE)
    runtime = _runtime(url, tmp_path, require_unicode_case_folding=True)

    assert runtime.upgrade() == "0001_people"
    assert runtime.preflight().is_at_head
    assert _second_spelling_is_refused(url) is True


def test_an_application_that_opts_out_migrates_an_ascii_only_database(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(ASCII_ONLY)
    runtime = _runtime(url, tmp_path, require_unicode_case_folding=False)

    assert runtime.upgrade() == "0001_people"
    assert runtime.preflight().is_at_head
    # What the requirement protects from: both spellings are stored.
    assert _second_spelling_is_refused(url) is False
    engine = sa.create_engine(url)
    try:
        with engine.connect() as connection:
            assert "folds case for ASCII letters only" in (
                unicode_case_folding_problem(connection) or ""
            )
    finally:
        engine.dispose()


def _trigrams(url: sa.URL, word: str) -> list[str]:
    """pg_trgm's trigrams of *word* in the database at *url*."""

    engine = sa.create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            return list(
                connection.scalar(sa.text("SELECT show_trgm(:word)"), {"word": word})
            )
    finally:
        engine.dispose()


def test_a_c_ctype_is_refused_by_the_ctype_requirement_where_lower_folds_unicode(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(C_CTYPE)
    runtime = _runtime(
        url,
        tmp_path,
        require_unicode_case_folding=True,
        require_unicode_ctype=True,
    )

    with pytest.raises(RuntimeError) as refusal:
        runtime.upgrade()
    with pytest.raises(RuntimeError) as preflight_refusal:
        runtime.preflight()

    message = str(refusal.value)
    assert (
        f'PostgreSQL database "{url.database}" classifies characters for ASCII only'
        in message
    )
    assert 'locale provider builtin, locale "C.UTF-8", LC_CTYPE "C"' in message
    assert "LC_CTYPE 'C.UTF-8'" in message
    assert str(preflight_refusal.value) == message
    assert _table_names(url) == set()


def test_the_case_folding_requirement_alone_accepts_a_c_ctype_that_folds_unicode(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(C_CTYPE)
    runtime = _runtime(url, tmp_path, require_unicode_case_folding=True)

    assert runtime.upgrade() == "0001_people"
    assert runtime.preflight().is_at_head
    assert _second_spelling_is_refused(url) is True
    # What the ctype requirement protects from: pg_trgm sees no word.
    assert _trigrams(url, "Привіт") == []
    engine = sa.create_engine(url)
    try:
        with engine.connect() as connection:
            assert "classifies characters for ASCII only" in (
                unicode_character_type_problem(connection) or ""
            )
    finally:
        engine.dispose()


def test_the_ctype_requirement_alone_refuses_an_ascii_only_libc_database(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(ASCII_ONLY)

    with pytest.raises(
        RuntimeError, match='locale provider libc, LC_CTYPE "C"\\)'
    ) as refusal:
        _runtime(
            url,
            tmp_path,
            require_unicode_case_folding=False,
            require_unicode_ctype=True,
        ).upgrade()

    assert "classifies characters for ASCII only" in str(refusal.value)
    assert _table_names(url) == set()


def test_a_unicode_ctype_migrates_under_both_requirements_and_has_trigrams(
    create_database: CreateDatabase, tmp_path: Path
) -> None:
    url = create_database(UNICODE_CTYPE)
    runtime = _runtime(
        url,
        tmp_path,
        require_unicode_case_folding=True,
        require_unicode_ctype=True,
    )

    assert runtime.upgrade() == "0001_people"
    assert runtime.preflight().is_at_head
    assert _second_spelling_is_refused(url) is True
    assert _trigrams(url, "Привіт") != []


def _gate(root: Path, **options: bool) -> tuple[PostgresReleaseGate, list[str]]:
    import psycopg2

    _alembic_project(root)
    port = make_url(GATE_URL).port
    harness = release_gate_harness(
        backend_root=root,
        namespace="kitlocale",
        purposes=("fresh",),
        connection_factory=psycopg2.connect,
        environ={**os.environ, "DATABASE_URL": GATE_URL},
        # A local second server is not on 5432; CI's is.
        allowed_ports=(None, 5432, port),
    )
    lines: list[str] = []
    return PostgresReleaseGate(harness, report=lines.append, **options), lines


def _creator(gate: PostgresReleaseGate, locale: str) -> Callable[[str], None]:
    import psycopg2

    def create(database: str) -> None:
        gate.harness.database_policy.validate(database)
        connection = psycopg2.connect(gate.harness.admin_dsn())
        try:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute(
                    f'CREATE DATABASE "{database}" TEMPLATE template0 {locale}'
                )
        finally:
            connection.close()

    return create


def _leftover_databases() -> list[str]:
    engine = sa.create_engine(resolve_sync_database_url(POSTGRES_URL))
    try:
        with engine.connect() as connection:
            return list(
                connection.scalars(
                    sa.text(
                        "SELECT datname FROM pg_database "
                        "WHERE datname LIKE 'kitlocale_release_%'"
                    )
                )
            )
    finally:
        engine.dispose()


def test_the_release_gate_by_default_refuses_an_ascii_only_database_first(
    tmp_path: Path,
) -> None:
    gate, lines = _gate(tmp_path)
    ran: list[str] = []
    scenario = ReleaseScenario(
        "fresh",
        (Upgrade(), Step("look a login up", ran.append)),
    )

    with pytest.raises(ReleaseGateError) as refusal:
        gate.run((scenario,), create_database=_creator(gate, ASCII_ONLY))

    message = str(refusal.value)
    assert "folds case for ASCII letters only" in message
    assert 'locale provider libc, LC_CTYPE "C"' in message
    assert "PostgresReleaseGate(..., require_unicode_case_folding=False)" in message
    assert ran == [] and lines == []
    assert _leftover_databases() == []


def test_the_release_gate_runs_on_a_unicode_database_and_opted_out_on_any(
    tmp_path: Path,
) -> None:
    scenario = ReleaseScenario("fresh", (Upgrade(),))

    gate, lines = _gate(tmp_path / "unicode")
    report = gate.run((scenario,), create_database=_creator(gate, UNICODE))
    assert report.head == "0001_people" and len(lines) == 1

    gate, _lines = _gate(tmp_path / "opted-out", require_unicode_case_folding=False)
    report = gate.run((scenario,), create_database=_creator(gate, ASCII_ONLY))
    assert report.head == "0001_people"


def test_the_release_gate_refuses_a_c_ctype_before_its_first_step_when_required(
    tmp_path: Path,
) -> None:
    gate, lines = _gate(
        tmp_path / "required",
        require_unicode_case_folding=True,
        require_unicode_ctype=True,
    )
    ran: list[str] = []
    scenario = ReleaseScenario(
        "fresh",
        (Upgrade(), Step("search a marker by trigrams", ran.append)),
    )

    with pytest.raises(ReleaseGateError) as refusal:
        gate.run((scenario,), create_database=_creator(gate, C_CTYPE))

    message = str(refusal.value)
    assert "classifies characters for ASCII only" in message
    assert 'LC_CTYPE "C"' in message
    assert ran == [] and lines == []
    assert _leftover_databases() == []

    # The case-folding requirement alone runs on it, as before.
    gate, _lines = _gate(tmp_path / "folding", require_unicode_case_folding=True)
    report = gate.run(
        (ReleaseScenario("fresh", (Upgrade(),)),),
        create_database=_creator(gate, C_CTYPE),
    )
    assert report.head == "0001_people"
