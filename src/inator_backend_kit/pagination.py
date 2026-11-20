"""Versioned cursor pagination primitives and SQLAlchemy keyset helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from typing import Any, Generic, Literal, TypeAlias, TypeVar
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import and_, or_
from sqlalchemy.sql import ColumnElement, Select

from .datetimes import require_bounded_datetime
from .validation import validate_storable_text


CursorValue: TypeAlias = datetime | date | int | str | UUID
CursorValueType: TypeAlias = (
    type[datetime] | type[date] | type[int] | type[str] | type[UUID]
)
SortDirection: TypeAlias = Literal["asc", "desc"]


class CursorError(ValueError):
    """Base class for a malformed or incompatible cursor."""

    code = "invalid_cursor"


class CursorNamespaceMismatch(CursorError):
    code = "cursor_namespace_mismatch"


class CursorSortMismatch(CursorError):
    code = "cursor_sort_mismatch"


class CursorVersionMismatch(CursorError):
    code = "cursor_version_mismatch"


class CursorShapeMismatch(CursorError):
    code = "cursor_shape_mismatch"


class CursorQueryMismatch(CursorError):
    """A well-formed cursor issued for another query of the same listing."""

    code = "cursor_query_mismatch"


CURSOR_ERROR_CODES: tuple[str, ...] = (
    CursorError.code,
    CursorNamespaceMismatch.code,
    CursorSortMismatch.code,
    CursorVersionMismatch.code,
    CursorShapeMismatch.code,
    CursorQueryMismatch.code,
)
"""Every ``detail.code`` the kit answers a refused cursor with (400)."""
CURSOR_ERROR_MESSAGE = "The page cursor is invalid or belongs to another listing"


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    if not value or len(value) > 8_192:
        raise CursorError("Cursor is empty or too large")
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True)
    except (ValueError, TypeError, binascii.Error) as exc:
        raise CursorError("Cursor is not valid URL-safe base64") from exc


CursorQuery: TypeAlias = Mapping[str, Any]


def _query_value(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, int | str):
        return value
    if isinstance(value, float):
        # json.dumps spells NaN and the infinities too; only equality matters.
        return value
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        # A filter is often a plain query parameter, so a naive datetime is
        # the client's: fingerprint it as given rather than answer 500.
        if value.tzinfo is None:
            return value.isoformat()
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("Cursor query keys must be strings")
        return {key: _query_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_query_value(item) for item in value]
    if isinstance(value, set | frozenset):
        return sorted(
            (_query_value(item) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    raise TypeError(f"Unsupported cursor query value type: {type(value).__name__}")


def _query_fingerprint(query: CursorQuery) -> str:
    canonical = json.dumps(
        _query_value(query), ensure_ascii=True, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    return _b64encode(hashlib.sha256(canonical).digest()[:18])


def _encode_value(value: CursorValue) -> list[str]:
    if isinstance(value, bool):
        raise TypeError("Boolean is not a supported cursor value")
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Cursor datetimes must include a timezone")
        return ["datetime", value.isoformat()]
    if isinstance(value, date):
        return ["date", value.isoformat()]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, UUID):
        return ["uuid", str(value)]
    if isinstance(value, str):
        return ["str", value]
    raise TypeError(f"Unsupported cursor value: {type(value).__name__}")


def _decode_value(encoded: Any, *, int_bits: int | None = 64) -> CursorValue:
    # An unsigned cursor is user-editable: a value of the right type but
    # outside what a database binds (an int past the column's range, NUL or
    # a lone surrogate, a datetime that overflows on conversion to UTC)
    # reached the driver and came back as a 500. It is a malformed cursor.
    if not isinstance(encoded, list) or len(encoded) != 2:
        raise CursorShapeMismatch("Cursor key entries must be [type, value] pairs")
    tag, raw = encoded
    if not isinstance(tag, str) or not isinstance(raw, str):
        raise CursorShapeMismatch("Cursor key type and value must be strings")
    try:
        if tag == "datetime":
            value = datetime.fromisoformat(raw)
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("timezone missing")
            return require_bounded_datetime(value)
        if tag == "date":
            return date.fromisoformat(raw)
        if tag == "int":
            if not raw or raw.strip() != raw:
                raise ValueError("invalid integer")
            number = int(raw, 10)
            if int_bits is not None and not (
                -(2 ** (int_bits - 1)) <= number < 2 ** (int_bits - 1)
            ):
                raise ValueError("integer out of range")
            return number
        if tag == "uuid":
            return UUID(raw)
        if tag == "str":
            return validate_storable_text(raw)
    except (ValueError, OverflowError) as exc:
        raise CursorShapeMismatch(f"Invalid {tag!r} cursor value") from exc
    raise CursorShapeMismatch(f"Unsupported cursor key type: {tag!r}")


class CursorCodec:
    """Encode and validate an opaque, resource-specific keyset cursor.

    Namespace, sort identifier, version and key types are part of the codec's
    contract.  A cursor produced for one endpoint or sort cannot silently be
    reused by another.  ``secret`` optionally adds an HMAC-SHA256 signature;
    unsigned cursors remain safe SQL bind values but are user-modifiable.
    ``decode`` refuses (``CursorShapeMismatch``) a value no database binds:
    an int outside ``int_bits`` (64; pass 32 when an int key is compared
    with an ``Integer`` column, ``None`` when it is compared with a
    ``Numeric`` expression and the listing bounds it itself), text with NUL
    or a lone surrogate, and a datetime outside the kit's bounded range.

    ``query`` binds a cursor to the request it was issued for: the filters,
    day or scope its page belongs to, as a mapping of JSON-like values
    (UUIDs, dates and datetimes too).  The cursor carries a fingerprint,
    not the values; ``decode`` with another query, or without one for a bound
    cursor (and the reverse), raises ``CursorQueryMismatch``.
    """

    def __init__(
        self,
        *,
        namespace: str,
        sort: str,
        key_types: Sequence[CursorValueType],
        version: int = 1,
        secret: str | bytes | None = None,
        int_bits: Literal[32, 64] | None = 64,
    ) -> None:
        if not namespace or len(namespace) > 128:
            raise ValueError("Cursor namespace must be 1..128 characters")
        if not sort or len(sort) > 128:
            raise ValueError("Cursor sort must be 1..128 characters")
        if type(version) is not int or version < 1:
            raise ValueError("Cursor version must be a positive integer")
        if not key_types:
            raise ValueError("Cursor must contain at least one key")
        if int_bits not in (32, 64, None):
            raise ValueError("Cursor int_bits must be 32, 64 or None")
        self.int_bits = int_bits
        allowed = {datetime, date, int, str, UUID}
        if any(value_type not in allowed for value_type in key_types):
            raise TypeError("Cursor key types must be datetime/date/int/str/UUID")

        self.namespace = namespace
        self.sort = sort
        self.key_types = tuple(key_types)
        self.version = version
        if isinstance(secret, str):
            secret = secret.encode("utf-8")
        if secret == b"":
            raise ValueError("Cursor signing secret cannot be empty")
        self._secret = secret

    def encode(self, *values: CursorValue, query: CursorQuery | None = None) -> str:
        self._validate_types(values)
        bits = self.int_bits
        for value in values:
            # What decode would refuse is not minted: the next page would
            # answer 400 as if the client had edited it.
            if (
                bits is not None
                and isinstance(value, int)
                and not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1)
            ):
                raise ValueError(
                    f"Cursor int key {value} is outside int{bits}; pass "
                    "int_bits=None for a key compared with a Numeric expression"
                )
        payload: dict[str, Any] = {
            "v": self.version,
            "n": self.namespace,
            "s": self.sort,
            "k": [_encode_value(value) for value in values],
        }
        if query is not None:
            payload["q"] = _query_fingerprint(query)
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        encoded = _b64encode(raw)
        if self._secret is None:
            return encoded
        signature = hmac.new(self._secret, raw, hashlib.sha256).digest()
        return f"{encoded}.{_b64encode(signature)}"

    def decode(
        self, cursor: str, *, query: CursorQuery | None = None
    ) -> tuple[CursorValue, ...]:
        expected_query = None if query is None else _query_fingerprint(query)
        encoded_payload, encoded_signature = self._split(cursor)
        raw = _b64decode(encoded_payload)
        if self._secret is not None:
            signature = _b64decode(encoded_signature)
            expected = hmac.new(self._secret, raw, hashlib.sha256).digest()
            if not hmac.compare_digest(signature, expected):
                raise CursorError("Cursor signature is invalid")

        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CursorError("Cursor payload is not valid JSON") from exc
        if not isinstance(payload, dict) or set(payload) - {"q"} != {
            "v",
            "n",
            "s",
            "k",
        }:
            raise CursorShapeMismatch("Cursor payload has an unexpected shape")
        if type(payload["v"]) is not int:
            raise CursorShapeMismatch("Cursor version must be an integer")
        if type(payload["n"]) is not str:
            raise CursorShapeMismatch("Cursor namespace must be a string")
        if type(payload["s"]) is not str:
            raise CursorShapeMismatch("Cursor sort must be a string")
        if payload["v"] != self.version:
            raise CursorVersionMismatch(
                f"Cursor version mismatch: expected {self.version!r}, got {payload['v']!r}"
            )
        if payload["n"] != self.namespace:
            raise CursorNamespaceMismatch(
                f"Cursor namespace mismatch: expected {self.namespace!r}, got {payload['n']!r}"
            )
        if payload["s"] != self.sort:
            raise CursorSortMismatch(
                f"Cursor sort mismatch: expected {self.sort!r}, got {payload['s']!r}"
            )
        if not isinstance(payload["k"], list):
            raise CursorShapeMismatch("Cursor keys must be a list")
        if "q" in payload and type(payload["q"]) is not str:
            raise CursorShapeMismatch("Cursor query must be a string")
        if payload.get("q") != expected_query:
            raise CursorQueryMismatch("Cursor belongs to another query of this listing")

        values = tuple(
            _decode_value(value, int_bits=self.int_bits) for value in payload["k"]
        )
        self._validate_types(values, error_type=CursorShapeMismatch)
        return values

    def decode_or_422(
        self, cursor: str, *, query: CursorQuery | None = None
    ) -> tuple[CursorValue, ...]:
        """Decode a cursor or raise a FastAPI-friendly HTTP 422 response.

        A compatibility API: new routes call :meth:`decode` and let the
        installed cursor handler answer 400. Like that handler, the message
        never echoes the cursor (a foreign namespace or sort is the
        client's text, and the expected ones are the server's).
        """
        try:
            return self.decode(cursor, query=query)
        except CursorError as exc:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail={"code": exc.code, "message": CURSOR_ERROR_MESSAGE},
            ) from exc

    def _split(self, cursor: str) -> tuple[str, str]:
        if not isinstance(cursor, str):
            raise CursorError("Cursor must be a string")
        parts = cursor.split(".")
        if self._secret is None:
            if len(parts) != 1:
                raise CursorError("Unsigned cursor has an unexpected signature")
            return parts[0], ""
        if len(parts) != 2 or not parts[1]:
            raise CursorError("Signed cursor is missing its signature")
        return parts[0], parts[1]

    def _validate_types(
        self,
        values: Sequence[CursorValue],
        *,
        error_type: type[Exception] = TypeError,
    ) -> None:
        if len(values) != len(self.key_types):
            raise error_type(
                f"Cursor expected {len(self.key_types)} keys, got {len(values)}"
            )
        for index, (value, expected) in enumerate(
            zip(values, self.key_types, strict=True)
        ):
            # PostgreSQL drivers such as asyncpg return a UUID subclass rather
            # than the exact stdlib ``uuid.UUID`` class.  It is wire-compatible
            # and already handled by ``_encode_value`` via ``isinstance``.
            # Keep exact checks for the other types so bool is not accepted as
            # int and datetime is not accepted where a date key is expected.
            if expected is UUID:
                valid = isinstance(value, UUID)
            else:
                valid = type(value) is expected
            if not valid:
                raise error_type(
                    f"Cursor key {index} must be {expected.__name__}, "
                    f"got {type(value).__name__}"
                )


T = TypeVar("T")


class CursorPage(BaseModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None
    has_more: bool = False


class CountedCursorPage(CursorPage[T], Generic[T]):
    """Opt-in cursor page carrying an endpoint-supplied filtered total."""

    total: int | None


def build_cursor_page(
    rows: Sequence[T],
    *,
    page_size: int,
    cursor_for: Callable[[T], str],
) -> CursorPage[T]:
    """Turn a ``page_size + 1`` keyset query result into a cursor page."""
    if isinstance(page_size, bool) or page_size < 1:
        raise ValueError("page_size must be a positive integer")
    has_more = len(rows) > page_size
    items = list(rows[:page_size])
    next_cursor = cursor_for(items[-1]) if has_more and items else None
    return CursorPage(items=items, next_cursor=next_cursor, has_more=has_more)


def build_counted_cursor_page(
    rows: Sequence[T],
    *,
    page_size: int,
    cursor_for: Callable[[T], str],
    total: int | None,
) -> CountedCursorPage[T]:
    """Build a cursor page with a total computed and supplied by the endpoint.

    The helper only projects an already-fetched ``page_size + 1`` row sequence.
    It never executes or derives a count query.
    """
    page = build_cursor_page(rows, page_size=page_size, cursor_for=cursor_for)
    return CountedCursorPage(
        items=page.items,
        next_cursor=page.next_cursor,
        has_more=page.has_more,
        total=total,
    )


def make_page_size_dependency(
    *,
    default: int = 50,
    minimum: int = 1,
    maximum: int = 100,
) -> Callable[..., int]:
    """Create a validated FastAPI ``limit`` query dependency."""
    if minimum < 1 or maximum < minimum or not minimum <= default <= maximum:
        raise ValueError("Require 1 <= minimum <= default <= maximum")

    from fastapi import Query

    def page_size(
        limit: int = Query(default=default, ge=minimum, le=maximum),
    ) -> int:
        return limit

    page_size.__name__ = f"page_size_{minimum}_{default}_{maximum}"
    return page_size


def _directions(
    count: int,
    direction: SortDirection | Sequence[SortDirection],
) -> tuple[SortDirection, ...]:
    values = (direction,) * count if isinstance(direction, str) else tuple(direction)
    if len(values) != count or any(value not in ("asc", "desc") for value in values):
        raise ValueError("Provide one asc/desc direction per keyset column")
    return values


def keyset_predicate(
    columns: Sequence[ColumnElement[Any]],
    values: Sequence[CursorValue],
    *,
    direction: SortDirection | Sequence[SortDirection] = "desc",
) -> ColumnElement[bool]:
    """Build a bound, lexicographic SQL predicate for rows after a cursor.

    Null cursor values are intentionally unsupported because portable NULL
    ordering requires an endpoint-specific policy. Use a non-null coalesced
    sort expression when nullable columns need pagination.
    """
    if not columns or len(columns) != len(values):
        raise ValueError("Keyset columns and values must have equal non-zero length")
    if any(value is None for value in values):
        raise ValueError("Keyset cursor values cannot be null")
    directions = _directions(len(columns), direction)

    branches: list[ColumnElement[bool]] = []
    for index, (column, value, item_direction) in enumerate(
        zip(columns, values, directions, strict=True)
    ):
        comparison = column < value if item_direction == "desc" else column > value
        prefix = [
            columns[prefix_index] == values[prefix_index]
            for prefix_index in range(index)
        ]
        branches.append(and_(*prefix, comparison) if prefix else comparison)
    return or_(*branches)


def keyset_order_by(
    columns: Sequence[ColumnElement[Any]],
    *,
    direction: SortDirection | Sequence[SortDirection] = "desc",
) -> tuple[ColumnElement[Any], ...]:
    if not columns:
        raise ValueError("At least one keyset column is required")
    directions = _directions(len(columns), direction)
    return tuple(
        column.desc() if item_direction == "desc" else column.asc()
        for column, item_direction in zip(columns, directions, strict=True)
    )


def apply_keyset(
    statement: Select[Any],
    *,
    columns: Sequence[ColumnElement[Any]],
    page_size: int,
    values: Sequence[CursorValue] | None = None,
    direction: SortDirection | Sequence[SortDirection] = "desc",
) -> Select[Any]:
    """Apply validated keyset filtering, ordering and ``limit + 1``."""
    if isinstance(page_size, bool) or page_size < 1:
        raise ValueError("page_size must be a positive integer")
    if values is not None:
        statement = statement.where(
            keyset_predicate(columns, values, direction=direction)
        )
    return statement.order_by(*keyset_order_by(columns, direction=direction)).limit(
        page_size + 1
    )
