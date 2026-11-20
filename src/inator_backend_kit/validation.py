"""Strict, bounded request-schema building blocks."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
)
from pydantic.fields import FieldInfo
from pydantic_core import PydanticCustomError


DEFAULT_JSON_MAX_BYTES = 64 * 1024
DEFAULT_HTTP_URL_MAX_LENGTH = 2048


# Validation error types of the character policy, the ``type`` of a 422 item.
TEXT_UNSTORABLE = "text_unstorable"
TEXT_NOT_SINGLE_LINE = "text_not_single_line"

# What no database column can keep: PostgreSQL refuses NUL in text and JSON,
# and a lone surrogate half has no UTF-8 encoding at all.
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")
# A single line also excludes line and paragraph separators.
_LINE_SEPARATORS = frozenset("\u2028\u2029")


def _breaks_single_line(character: str) -> bool:
    # Category Cc: the C0 controls (Tab, LF, CR and the rest), DEL and C1.
    return unicodedata.category(character) == "Cc" or character in _LINE_SEPARATORS


def validate_storable_text(value: str, *, single_line: bool = False) -> str:
    """Return ``value`` when a database can store it, or raise a ``ValueError``.

    Every text is refused with NUL or a lone surrogate half (``text_unstorable``).
    ``single_line`` also refuses a control character (Tab, LF, CR and every
    other C0 control, DEL, C1) and the Unicode line and paragraph separators
    (``text_not_single_line``): for names, titles and labels, which are shown
    and exported as one line. Multi-line text such as notes keeps its line
    breaks and tabs. The raised ``PydanticCustomError`` is a ``ValueError``, so
    the function also works outside a Pydantic model.
    """

    if _UNSTORABLE.search(value):
        raise PydanticCustomError(
            TEXT_UNSTORABLE,
            "Text cannot contain NUL or unpaired surrogate characters",
        )
    if single_line and any(_breaks_single_line(character) for character in value):
        raise PydanticCustomError(
            TEXT_NOT_SINGLE_LINE,
            "Text must be a single line without tabs or control characters",
        )
    return value


# The metadata may sit on a nullable annotation (``Annotated[str | None,
# bounded_string(...)]``), where it wraps the whole schema and also sees None.
def _storable_text(value: Any) -> Any:
    return validate_storable_text(value) if isinstance(value, str) else value


def _single_line_text(value: Any) -> Any:
    if isinstance(value, str):
        return validate_storable_text(value, single_line=True)
    return value


def storable_text(*, single_line: bool = False) -> AfterValidator:
    """Pydantic metadata applying :func:`validate_storable_text` to a ``str``.

    :func:`bounded_string` applies the policy itself; use this one on a string
    whose bounds come from elsewhere, such as ``Field(max_length=...)``. A
    value that is not a string (``None`` on a nullable field) passes as it is.
    """

    return AfterValidator(_single_line_text if single_line else _storable_text)


def replace_unstorable_text(value: str, replacement: str = "\ufffd") -> str:
    """Replace NUL and lone surrogate halves, for text that is kept, not refused.

    For input the application must accept as it comes, such as an imported
    file or a device's telemetry: the default replacement is U+FFFD, and
    ``replacement=""`` drops the characters.
    """

    return _UNSTORABLE.sub(replacement, value)


def replace_unstorable_json(value: Any, replacement: str = "\ufffd") -> Any:
    """:func:`replace_unstorable_text` through a JSON-compatible value.

    Strings in lists, tuples and mapping values are cleaned. A mapping key with
    an unstorable character is dropped with its value, because a cleaned key
    could collide with another one.
    """

    if isinstance(value, str):
        return replace_unstorable_text(value, replacement)
    if isinstance(value, list):
        return [replace_unstorable_json(item, replacement) for item in value]
    if isinstance(value, tuple):
        return tuple(replace_unstorable_json(item, replacement) for item in value)
    if isinstance(value, dict):
        return {
            key: replace_unstorable_json(item, replacement)
            for key, item in value.items()
            if not (isinstance(key, str) and _UNSTORABLE.search(key))
        }
    return value


@dataclass(frozen=True)
class _BoundedString(StringConstraints):
    """String constraints followed by the character policy."""

    single_line: bool = False

    def __iter__(self) -> Iterator[Any]:
        yield from super().__iter__()
        yield storable_text(single_line=self.single_line)


class StrictRequestModel(BaseModel):
    """Reject unknown request fields instead of silently ignoring typos."""

    model_config = ConfigDict(extra="forbid")


def bounded_string(
    *,
    max_length: int,
    min_length: int | None = None,
    strip_whitespace: bool = False,
    pattern: str | None = None,
    to_lower: bool | None = None,
    to_upper: bool | None = None,
    single_line: bool = False,
) -> StringConstraints:
    """Build reusable Pydantic metadata for a bounded string annotation.

    The text also passes :func:`validate_storable_text`: NUL and lone surrogate
    halves are refused with 422, and with ``single_line`` every control
    character and line break too. The check runs after ``strip_whitespace``.
    """

    if max_length < 1:
        raise ValueError("max_length must be positive")
    if min_length is not None and min_length < 0:
        raise ValueError("min_length must be non-negative")
    if min_length is not None and min_length > max_length:
        raise ValueError("min_length cannot exceed max_length")
    if to_lower and to_upper:
        raise ValueError("to_lower and to_upper cannot both be enabled")
    return _BoundedString(
        strip_whitespace=strip_whitespace,
        to_lower=to_lower,
        to_upper=to_upper,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
        single_line=single_line,
    )


def bounded_collection(
    *,
    max_length: int,
    min_length: int | None = None,
) -> FieldInfo:
    """Build Pydantic metadata that caps a list, set, tuple or mapping."""

    if max_length < 1:
        raise ValueError("max_length must be positive")
    if min_length is not None and min_length < 0:
        raise ValueError("min_length must be non-negative")
    if min_length is not None and min_length > max_length:
        raise ValueError("min_length cannot exceed max_length")
    return Field(min_length=min_length, max_length=max_length)


Name128 = Annotated[
    str,
    bounded_string(
        min_length=1,
        max_length=128,
        strip_whitespace=True,
    ),
]
Tag64 = Annotated[
    str,
    bounded_string(
        min_length=1,
        max_length=64,
        strip_whitespace=True,
    ),
]
Host256 = Annotated[
    str,
    bounded_string(
        min_length=1,
        max_length=256,
        strip_whitespace=True,
    ),
]
Notes20000 = Annotated[str, bounded_string(max_length=20_000)]


def normalize_optional_string(value: str | None) -> str | None:
    """Trim a nullable string and collapse blank input to ``None``."""

    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def normalize_domain(value: str) -> str:
    """Return a lower-case, IDNA-normalized DNS name."""

    normalized = value.strip().rstrip(".").lower()
    if not normalized:
        raise ValueError("domain cannot be blank")
    try:
        normalized = normalized.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("domain is not valid IDNA") from exc
    if len(normalized) > 253:
        raise ValueError("domain must be at most 253 characters")
    labels = normalized.split(".")
    if any(
        not label
        or len(label) > 63
        or label.startswith("-")
        or label.endswith("-")
        or not all(character.isalnum() or character == "-" for character in label)
        for label in labels
    ):
        raise ValueError("domain contains an invalid DNS label")
    return normalized


def validate_http_url(
    value: str,
    *,
    max_length: int = DEFAULT_HTTP_URL_MAX_LENGTH,
) -> str:
    """Validate and return an absolute HTTP(S) URL without fetching it."""

    normalized = value.strip()
    if not normalized:
        raise ValueError("url cannot be blank")
    if len(normalized) > max_length:
        raise ValueError(f"url must be at most {max_length} characters")
    if any(character.isspace() or ord(character) < 32 for character in normalized):
        raise ValueError("url cannot contain whitespace or control characters")
    # A lone surrogate half has no UTF-8 form: accepted here, it failed at
    # the database driver with a 500.
    validate_storable_text(normalized)
    try:
        parsed = urlsplit(normalized)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("url has an invalid port") from exc
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("url must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url cannot contain credentials")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("url port must be between 1 and 65535")
    return normalized


def validate_optional_http_url(
    value: str | None,
    *,
    max_length: int = DEFAULT_HTTP_URL_MAX_LENGTH,
) -> str | None:
    """Validate a nullable HTTP(S) URL, collapsing blank input to ``None``."""

    normalized = normalize_optional_string(value)
    if normalized is None:
        return None
    return validate_http_url(normalized, max_length=max_length)


def validate_json_size(
    value: Any,
    *,
    max_bytes: int = DEFAULT_JSON_MAX_BYTES,
) -> Any:
    """Require a JSON-serializable value whose compact UTF-8 form is bounded."""

    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError("value must be JSON serializable") from exc
    if len(encoded) > max_bytes:
        raise ValueError(f"value must be at most {max_bytes} JSON bytes")
    return value


def _require_storable_json(value: Any) -> None:
    # An explicit stack: a value nested as deep as the JSON parser allows
    # must not reach Python's recursion limit here. A container met again
    # (shared, or a cycle the size check then refuses) is not walked twice.
    pending = [value]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            validate_storable_text(item)
            continue
        if not isinstance(item, (list, tuple, dict)) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, (list, tuple)):
            pending.extend(item)
        else:
            for key, nested in item.items():
                if isinstance(key, str):
                    validate_storable_text(key)
                pending.append(nested)


def bounded_json(
    *, max_bytes: int = DEFAULT_JSON_MAX_BYTES, storable: bool = True
) -> AfterValidator:
    """Build Pydantic metadata for a byte-bounded JSON-compatible value.

    Every string and key in the value also passes
    :func:`validate_storable_text` (``text_unstorable``): PostgreSQL refuses
    ``\\u0000`` in ``jsonb`` and in text. ``storable=False`` lets such a value
    through for an endpoint that stores it through
    :func:`replace_unstorable_json`.
    """

    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")

    def validate(value: Any) -> Any:
        # First: the size check's UTF-8 encoding fails on a lone surrogate.
        if storable:
            _require_storable_json(value)
        return validate_json_size(value, max_bytes=max_bytes)

    return AfterValidator(validate)
