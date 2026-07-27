"""Strict, bounded request-schema building blocks."""

from __future__ import annotations

import json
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


DEFAULT_JSON_MAX_BYTES = 64 * 1024
DEFAULT_HTTP_URL_MAX_LENGTH = 2048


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
) -> StringConstraints:
    """Build reusable Pydantic metadata for a bounded string annotation."""

    if max_length < 1:
        raise ValueError("max_length must be positive")
    if min_length is not None and min_length < 0:
        raise ValueError("min_length must be non-negative")
    if min_length is not None and min_length > max_length:
        raise ValueError("min_length cannot exceed max_length")
    if to_lower and to_upper:
        raise ValueError("to_lower and to_upper cannot both be enabled")
    return StringConstraints(
        strip_whitespace=strip_whitespace,
        to_lower=to_lower,
        to_upper=to_upper,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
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


def bounded_json(*, max_bytes: int = DEFAULT_JSON_MAX_BYTES) -> AfterValidator:
    """Build Pydantic metadata for a byte-bounded JSON-compatible value."""

    if max_bytes < 1:
        raise ValueError("max_bytes must be positive")

    def validate(value: Any) -> Any:
        return validate_json_size(value, max_bytes=max_bytes)

    return AfterValidator(validate)
