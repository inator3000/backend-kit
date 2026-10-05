"""Whether a PostgreSQL database folds case beyond ASCII.

``lower()`` follows the database's character type. In a database created
with ``LC_CTYPE=C`` (``initdb --no-locale``, ``--locale=C``, some managed
defaults) or with the SQL_ASCII encoding it folds ASCII letters only:
``lower('Ä')`` stays ``'Ä'``. Nothing fails there. A unique index on
``lower(login)`` simply accepts ``Änne`` next to ``änne``, and a lookup by
the other spelling finds nothing.

An application whose lookups or unique indexes rely on ``lower()`` states the
precondition instead of finding out from a user:
``AlembicMigrationRuntime(require_unicode_case_folding=True)`` refuses such a
database before it migrates and in the preflight, and
``PostgresReleaseGate(require_unicode_case_folding=True)`` refuses its
rehearsal databases with the same sentence.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence

from sqlalchemy.engine import Connection

# 'Ä' and 'ä' by code point, so the statement itself is plain ASCII whatever
# the client encoding is. One letter stands for all: a character type either
# knows letters beyond ASCII or it does not.
_PROBE = (
    "SELECT current_setting('server_encoding'), lower(chr(196)) = chr(228), "
    "current_database()"
)
# Every pg_database column by name: the locale columns differ between
# PostgreSQL majors (datlocprovider since 15, daticulocale renamed to
# datlocale in 17).
_LOCALE = (
    "SELECT to_jsonb(d)::text FROM pg_database AS d "
    "WHERE d.datname = current_database()"
)
_PROVIDERS = {"c": "libc", "i": "icu", "b": "builtin"}

RowQuery = Callable[[str], Sequence[Sequence[object]]]


def _described_locale(encoding: str, catalog: dict[str, object]) -> str:
    provider = _PROVIDERS.get(str(catalog.get("datlocprovider", "c")), "libc")
    parts = [f"encoding {encoding}", f"locale provider {provider}"]
    # Set for the icu and builtin providers only; libc is named by LC_CTYPE.
    provider_locale = catalog.get("datlocale") or catalog.get("daticulocale")
    if provider_locale:
        parts.append(f'locale "{provider_locale}"')
    else:
        parts.append(f'LC_CTYPE "{catalog.get("datctype", "?")}"')
    return ", ".join(parts)


def case_folding_problem(query: RowQuery) -> str | None:
    """Why the connected PostgreSQL database cannot fold Unicode case, or None.

    ``query(statement)`` runs one statement on the database and returns its
    rows. The sentence names the database, its encoding and its locale.
    """

    encoding, folds, database = query(_PROBE)[0]
    if folds is True:
        return None
    catalog = json.loads(str(query(_LOCALE)[0][0]))
    return (
        f'PostgreSQL database "{database}" folds case for ASCII letters only '
        f"({_described_locale(str(encoding), catalog)}): lower('Ä') is not 'ä' "
        "there, so case-insensitive lookups and unique indexes built on lower() "
        "would treat 'Änne' and 'änne' as two values. Use a UTF8 database with a "
        "Unicode-aware character type, for example CREATE DATABASE ... TEMPLATE "
        "template0 ENCODING 'UTF8' LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' "
        "(PostgreSQL 17 or newer) or LC_CTYPE 'en_US.UTF-8', and move existing "
        "data there with pg_dump and pg_restore."
    )


def unicode_case_folding_problem(connection: Connection) -> str | None:
    """``case_folding_problem`` for a SQLAlchemy connection.

    Always None on another database than PostgreSQL: SQLite's ``lower()`` is
    ASCII-only by design and is what test suites run on.
    """

    if connection.dialect.name != "postgresql":
        return None
    return case_folding_problem(
        lambda statement: connection.exec_driver_sql(statement).all()
    )


__all__ = ["RowQuery", "case_folding_problem", "unicode_case_folding_problem"]
