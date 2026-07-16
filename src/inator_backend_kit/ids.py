"""Entity identifiers and an RFC 9562 UUIDv7 generator.

The kit deliberately supports both the integer identifiers used by existing
applications and UUID identifiers used by new applications.  JWT subjects and
route parameters must therefore be parsed against the owning model instead of
being coerced to ``int`` unconditionally.
"""
from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any, Literal, TypeAlias
from uuid import UUID


EntityId: TypeAlias = int | UUID
EntityIdKind: TypeAlias = Literal["auto", "int", "uuid"]
EntityIdParser: TypeAlias = Callable[[Any], EntityId]


class InvalidEntityId(ValueError):
    """Raised when an external value is not a supported entity identifier."""


_INTEGER_RE = re.compile(r"^[+-]?\d+$")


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
            return value
        if isinstance(value, str) and _INTEGER_RE.fullmatch(value.strip()):
            try:
                return int(value.strip(), 10)
            except ValueError:
                pass
        if kind == "int":
            raise InvalidEntityId("Entity id must be an integer")

    if kind in ("auto", "uuid"):
        if isinstance(value, UUID):
            return value
        if isinstance(value, str):
            try:
                return UUID(value.strip())
            except (ValueError, AttributeError):
                pass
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
        return lambda value: parse_entity_id(value, kind="int")
    if python_type is UUID:
        return lambda value: parse_entity_id(value, kind="uuid")
    raise TypeError(
        f"Unsupported id type {python_type!r} for "
        f"{getattr(model, '__name__', model)!r}; pass an explicit id_parser"
    )


_UUID7_LOCK = threading.Lock()
_UUID7_LAST_MILLISECONDS = -1
_UUID7_LAST_RANDOM = -1
_UUID7_RANDOM_MASK = (1 << 74) - 1
_UUID7_RANDOM_B_MASK = (1 << 62) - 1
_UUID7_TIMESTAMP_MASK = (1 << 48) - 1


def uuid7() -> UUID:
    """Generate a monotonic, thread-safe UUIDv7 as specified by RFC 9562.

    Python 3.11/3.12 do not provide ``uuid.uuid7``.  This implementation uses
    the 48-bit Unix millisecond timestamp plus 74 cryptographically random
    bits.  Within the same millisecond (and across small clock rollbacks), the
    random field is incremented so identifiers remain monotonically ordered.
    """
    global _UUID7_LAST_MILLISECONDS, _UUID7_LAST_RANDOM

    milliseconds = time.time_ns() // 1_000_000
    if milliseconds < 0 or milliseconds > _UUID7_TIMESTAMP_MASK:
        raise ValueError("Current timestamp is outside the UUIDv7 range")

    with _UUID7_LOCK:
        if milliseconds > _UUID7_LAST_MILLISECONDS:
            random_bits = secrets.randbits(74)
        else:
            milliseconds = _UUID7_LAST_MILLISECONDS
            random_bits = (_UUID7_LAST_RANDOM + 1) & _UUID7_RANDOM_MASK
            if random_bits == 0:
                milliseconds += 1
                if milliseconds > _UUID7_TIMESTAMP_MASK:
                    raise OverflowError("UUIDv7 timestamp exhausted")
                random_bits = secrets.randbits(74)

        _UUID7_LAST_MILLISECONDS = milliseconds
        _UUID7_LAST_RANDOM = random_bits

    random_a = random_bits >> 62
    random_b = random_bits & _UUID7_RANDOM_B_MASK
    value = (
        (milliseconds << 80)
        | (0b0111 << 76)
        | (random_a << 64)
        | (0b10 << 62)
        | random_b
    )
    return UUID(int=value)


def uuid7_milliseconds(value: UUID) -> int:
    """Return the Unix millisecond timestamp embedded in a UUIDv7."""
    if value.version != 7:
        raise ValueError("Expected a UUIDv7 value")
    return value.int >> 80
