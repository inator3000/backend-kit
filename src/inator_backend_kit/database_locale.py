"""Whether a PostgreSQL database folds case beyond ASCII.

``lower()`` follows the database's character type. In a database created
with ``LC_CTYPE=C`` (``initdb --no-locale``, ``--locale=C``, some managed
defaults) or with the SQL_ASCII encoding it folds ASCII letters only:
``lower('Ä')`` stays ``'Ä'``. Nothing fails there. A unique index on
``lower(login)`` simply accepts ``Änne`` next to ``änne``, and a lookup by
the other spelling finds nothing.

Since 1.4.0 the kit states that precondition for every application instead
of each one finding out from a user: ``AlembicMigrationRuntime`` refuses such
a database before it migrates and in the preflight, and
``PostgresReleaseGate`` refuses its rehearsal databases with the same
sentence. An application that does not rely on ``lower()`` beyond ASCII opts
out with ``require_unicode_case_folding=False``.

Case folding is not the whole story. ``lower()`` follows the collation
provider, but some features classify characters by the database's libc
``LC_CTYPE`` whatever the provider: when it is ``C`` or ``POSIX``,
``pg_trgm`` takes every non-ASCII letter for a word separator, so
``show_trgm('Привіт')`` is empty and two Cyrillic names have no trigrams in
common to compare, even in a builtin ``C.UTF-8``
database created on a cluster initialised with the ``C`` locale (the new
database inherits ``LC_CTYPE 'C'`` from ``template0``). Its ``lower()``
folds Unicode, so the case-folding check accepts it. An application that
relies on such a feature also passes ``require_unicode_ctype=True`` to the
same two classes, which then refuse a ``C`` or ``POSIX`` ``LC_CTYPE`` at the
same point.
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
        f"({_described_with_ctype(str(encoding), catalog)}): lower('Ä') is not "
        "'ä' there, so case-insensitive lookups and unique indexes built on "
        "lower() would treat 'Änne' and 'änne' as two values. Recreate it as a "
        "UTF8 database with a UTF-8 libc locale or an ICU locale, for example "
        "CREATE DATABASE ... TEMPLATE template0 ENCODING 'UTF8' "
        "LC_COLLATE 'en_US.UTF-8' LC_CTYPE 'en_US.UTF-8', or ENCODING 'UTF8' "
        "LOCALE_PROVIDER icu ICU_LOCALE 'und', or LOCALE_PROVIDER builtin "
        "BUILTIN_LOCALE 'C.UTF-8' (PostgreSQL 17 or newer), and move existing "
        "data there with pg_dump and pg_restore."
    )


def _described_with_ctype(encoding: str, catalog: dict[str, object]) -> str:
    described = _described_locale(encoding, catalog)
    if "LC_CTYPE" not in described:
        described += f', LC_CTYPE "{catalog.get("datctype", "?")}"'
    return described


def case_folding_refusal(problem: str, owner: str) -> str:
    """``problem`` as a refusal of ``owner``, with the way to opt out.

    ``owner`` is the class that refuses, by name: the sentence tells an
    application that does not rely on ``lower()`` beyond ASCII which
    argument turns the check off.
    """

    return (
        f"{problem} {owner} refuses this database because "
        "require_unicode_case_folding is True by default; an application "
        "whose lookups and unique indexes do not rely on lower() beyond ASCII "
        f"can pass {owner}(..., require_unicode_case_folding=False) instead."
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


# The libc character types that know ASCII letters only.
_ASCII_ONLY_CTYPES = frozenset({"C", "POSIX"})


def character_type_problem(query: RowQuery) -> str | None:
    """Why the connected PostgreSQL database's LC_CTYPE knows ASCII only, or None.

    ``query(statement)`` runs one statement on the database and returns its
    rows. The sentence names the database, its encoding and its locale.
    """

    catalog = json.loads(str(query(_LOCALE)[0][0]))
    ctype = str(catalog.get("datctype", ""))
    if ctype.upper() not in _ASCII_ONLY_CTYPES:
        return None
    encoding = query("SELECT current_setting('server_encoding')")[0][0]
    described = _described_with_ctype(str(encoding), catalog)
    return (
        f'PostgreSQL database "{catalog.get("datname", "?")}" classifies '
        f"characters for ASCII only ({described}): pg_trgm and other features "
        "that read the libc LC_CTYPE, whatever the collation provider, take "
        "every non-ASCII letter for a word separator there: show_trgm('Привіт') "
        "is empty, and trigram search misses Cyrillic names and splits accented "
        "ones. Create the "
        "database with a Unicode LC_CTYPE, for example CREATE DATABASE ... "
        "TEMPLATE template0 ENCODING 'UTF8' LOCALE_PROVIDER builtin "
        "BUILTIN_LOCALE 'C.UTF-8' LC_COLLATE 'C.UTF-8' LC_CTYPE 'C.UTF-8' "
        "(PostgreSQL 17 or newer) or LC_CTYPE 'en_US.UTF-8', and move existing "
        "data there with pg_dump and pg_restore."
    )


def unicode_character_type_problem(connection: Connection) -> str | None:
    """``character_type_problem`` for a SQLAlchemy connection.

    Always None on another database than PostgreSQL, like
    ``unicode_case_folding_problem``.
    """

    if connection.dialect.name != "postgresql":
        return None
    return character_type_problem(
        lambda statement: connection.exec_driver_sql(statement).all()
    )


__all__ = [
    "RowQuery",
    "case_folding_problem",
    "case_folding_refusal",
    "character_type_problem",
    "unicode_case_folding_problem",
    "unicode_character_type_problem",
]
