"""Entity identifiers and Python's RFC 9562 UUIDv7 generator.

The kit deliberately supports both the integer identifiers used by existing
applications and UUID identifiers used by new applications.  JWT subjects and
route parameters must therefore be parsed against the owning model instead of
being coerced to ``int`` unconditionally.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Literal, TypeAlias
from uuid import UUID, uuid7 as uuid7

from sqlalchemy import BigInteger, Integer, SmallInteger


EntityId: TypeAlias = int | UUID
EntityIdKind: TypeAlias = Literal["auto", "int", "uuid"]
EntityIdParser: TypeAlias = Callable[[Any], EntityId]


class InvalidEntityId(ValueError):
    """Raised when an external value is not a supported entity identifier."""


# ASCII digits only, no plus sign and no padding: '+7', ' 7 ' and '٧' (an
# Arabic-Indic seven) loaded row 7 under URLs, cache keys and log lines that
# differ from the one a client was given.
_INTEGER_RE = re.compile(r"-?[0-9]+", re.ASCII)

# The same for UUIDs: only the hyphenated 36-character form, without padding,
# braces or a ``urn:uuid:`` prefix.  The hex digits are read in either case,
# as RFC 9562 has it; the parsed id is always written back in lower case.
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.ASCII | re.IGNORECASE,
)

# No database key is wider than a signed 64-bit integer: a larger number names
# nothing, and binding it made the driver fail (a 500 instead of the 404).
_INT64_BITS = 64


def _in_signed_range(value: int, bits: int) -> int:
    if not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
        raise InvalidEntityId("Entity id is out of range")
    return value


def parse_entity_id(value: Any, *, kind: EntityIdKind = "auto") -> EntityId:
    """Parse an integer or UUID entity identifier.

    ``auto`` preserves integer application compatibility by trying a decimal
    integer before UUID.  Callers that know their schema should prefer an
    explicit kind or :func:`entity_id_parser_for_model`.
    """
    if kind not in ("auto", "int", "uuid"):
        raise ValueError(f"Unsupported entity id kind: {kind}")
    if isinstance(value, bool) or value is None:
        raise InvalidEntityId("Entity id must be an integer or UUID")

    if kind in ("auto", "int"):
        if isinstance(value, int):
            return _in_signed_range(value, _INT64_BITS)
        if isinstance(value, str) and _INTEGER_RE.fullmatch(value):
            try:
                number = int(value, 10)
            except ValueError:
                pass
            else:
                return _in_signed_range(number, _INT64_BITS)
        if kind == "int":
            raise InvalidEntityId("Entity id must be an integer")

    if kind in ("auto", "uuid"):
        if isinstance(value, UUID):
            return value
        if isinstance(value, str) and _UUID_RE.fullmatch(value):
            return UUID(value)
        if kind == "uuid":
            raise InvalidEntityId("Entity id must be a UUID")

    raise InvalidEntityId("Entity id must be an integer or UUID")


def entity_id_parser_for_model(
    model: type,
    parser: EntityIdParser | None = None,
) -> EntityIdParser:
    """Return an ID parser inferred from a SQLAlchemy model's ``id`` column.

    A caller-provided parser always wins.  SQLAlchemy integer and UUID columns
    are recognized without importing dialect-specific classes.  An explicit
    parser is required when a custom identifier type cannot be inferred.
    """
    if parser is not None:
        return parser

    try:
        id_attribute = getattr(model, "id")
        column = id_attribute.property.columns[0]
        python_type = column.type.python_type
    except (AttributeError, IndexError, NotImplementedError) as exc:
        raise TypeError(
            f"Cannot infer the id type for {getattr(model, '__name__', model)!r}; "
            "pass an explicit id_parser"
        ) from exc

    if python_type is int:
        bits = _integer_bits(column.type)
        return lambda value: _in_signed_range(
            parse_entity_id(value, kind="int"), bits
        )
    if python_type is UUID:
        return lambda value: parse_entity_id(value, kind="uuid")
    raise TypeError(
        f"Unsupported id type {python_type!r} for "
        f"{getattr(model, '__name__', model)!r}; pass an explicit id_parser"
    )


def _integer_bits(column_type: Any) -> int:
    # PostgreSQL stores Integer as int4 and SmallInteger as int2: an id past
    # the column's width cannot exist there and fails to bind.
    if isinstance(column_type, BigInteger):
        return 64
    if isinstance(column_type, SmallInteger):
        return 16
    if isinstance(column_type, Integer):
        return 32
    return _INT64_BITS


def uuid7_milliseconds(value: UUID) -> int:
    """Return the Unix millisecond timestamp embedded in a UUIDv7."""
    if value.version != 7:
        raise ValueError("Expected a UUIDv7 value")
    return value.time
