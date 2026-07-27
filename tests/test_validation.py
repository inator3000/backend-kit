from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import AfterValidator, Field, ValidationError

from inator_backend_kit.validation import (
    Name128,
    StrictRequestModel,
    bounded_collection,
    bounded_json,
    bounded_string,
    normalize_domain,
    normalize_optional_string,
    validate_http_url,
    validate_json_size,
    validate_optional_http_url,
)


class _Payload(StrictRequestModel):
    name: Name128
    tags: Annotated[
        list[Annotated[str, bounded_string(max_length=8)]],
        bounded_collection(max_length=2),
    ] = Field(default_factory=list)
    metadata: Annotated[dict[str, Any], bounded_json(max_bytes=32)] = Field(
        default_factory=dict
    )


def test_strict_request_model_rejects_unknown_fields_and_bounds_values() -> None:
    payload = _Payload(name="  Asuka  ", tags=["one", "two"])
    assert payload.name == "Asuka"

    with pytest.raises(ValidationError, match="Extra inputs"):
        _Payload(name="Asuka", typo=True)
    with pytest.raises(ValidationError, match="too_long"):
        _Payload(name="Asuka", tags=["one", "two", "three"])
    with pytest.raises(ValidationError, match="string_too_long"):
        _Payload(name="Asuka", tags=["x" * 9])
    with pytest.raises(ValidationError, match="value must be at most 32 JSON bytes"):
        _Payload(name="Asuka", metadata={"payload": "x" * 30})


def test_bounded_metadata_factories_validate_their_contract() -> None:
    with pytest.raises(ValueError, match="max_length"):
        bounded_string(max_length=0)
    with pytest.raises(ValueError, match="cannot exceed"):
        bounded_string(min_length=2, max_length=1)
    with pytest.raises(ValueError, match="cannot both"):
        bounded_string(max_length=8, to_lower=True, to_upper=True)
    with pytest.raises(ValueError, match="max_length"):
        bounded_collection(max_length=0)
    with pytest.raises(ValueError, match="cannot exceed"):
        bounded_collection(min_length=2, max_length=1)
    with pytest.raises(ValueError, match="max_bytes"):
        bounded_json(max_bytes=0)


def test_domain_normalization_is_idna_aware_and_strict() -> None:
    assert normalize_domain(" Приклад.УКР. ") == "xn--80aikifvh.xn--j1amh"
    assert normalize_domain("API.Example.COM.") == "api.example.com"

    for invalid in ("", ".example.com", "-bad.example", "bad_.example"):
        with pytest.raises(ValueError):
            normalize_domain(invalid)


def test_http_url_validation_rejects_unsafe_or_ambiguous_inputs() -> None:
    assert validate_http_url(" https://example.com:8443/path ") == (
        "https://example.com:8443/path"
    )
    assert validate_optional_http_url("  ") is None
    assert normalize_optional_string("  value ") == "value"

    for invalid in (
        "ftp://example.com/file",
        "/relative",
        "https://user:secret@example.com",
        "https://example.com:99999",
        "https://example.com/a path",
        "https://example.com/\nheader",
    ):
        with pytest.raises(ValueError):
            validate_http_url(invalid)


def test_json_size_validation_uses_compact_utf8_bytes() -> None:
    value = {"emoji": "🔥"}
    assert validate_json_size(value, max_bytes=16) is value

    with pytest.raises(ValueError, match="JSON serializable"):
        validate_json_size({"values": {1, 2}}, max_bytes=100)
    with pytest.raises(ValueError, match="JSON bytes"):
        validate_json_size(value, max_bytes=15)


def test_bounded_json_returns_pydantic_validator_metadata() -> None:
    assert isinstance(bounded_json(), AfterValidator)
