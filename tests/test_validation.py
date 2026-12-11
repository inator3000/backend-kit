from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import AfterValidator, BaseModel, Field, ValidationError

from inator_backend_kit.validation import (
    Name128,
    StrictRequestModel,
    bounded_collection,
    bounded_json,
    bounded_string,
    normalize_domain,
    normalize_optional_string,
    replace_unstorable_json,
    replace_unstorable_text,
    storable_text,
    validate_http_url,
    validate_json_size,
    validate_optional_http_url,
    validate_storable_text,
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
    payload = _Payload(name="  Casey  ", tags=["one", "two"])
    assert payload.name == "Casey"

    with pytest.raises(ValidationError, match="Extra inputs"):
        _Payload(name="Casey", typo=True)
    with pytest.raises(ValidationError, match="too_long"):
        _Payload(name="Casey", tags=["one", "two", "three"])
    with pytest.raises(ValidationError, match="string_too_long"):
        _Payload(name="Casey", tags=["x" * 9])
    with pytest.raises(ValidationError, match="value must be at most 32 JSON bytes"):
        _Payload(name="Casey", metadata={"payload": "x" * 30})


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


def test_an_http_url_a_database_cannot_store_is_refused_as_unstorable_text() -> None:
    class Link(BaseModel):
        url: Annotated[str, AfterValidator(validate_http_url)]

    for unstorable in ("https://example.com/\ud800", "https://example.com/?q=\udfff"):
        with pytest.raises(ValidationError) as refused:
            Link(url=unstorable)
        assert refused.value.errors()[0]["type"] == "text_unstorable"
    assert Link(url="https://example.com/caf\u00e9").url == "https://example.com/café"


def test_json_size_validation_uses_compact_utf8_bytes() -> None:
    value = {"emoji": "🔥"}
    assert validate_json_size(value, max_bytes=16) is value

    with pytest.raises(ValueError, match="JSON serializable"):
        validate_json_size({"values": {1, 2}}, max_bytes=100)
    with pytest.raises(ValueError, match="JSON bytes"):
        validate_json_size(value, max_bytes=15)


def test_bounded_json_returns_pydantic_validator_metadata() -> None:
    assert isinstance(bounded_json(), AfterValidator)


class _Texts(StrictRequestModel):
    label: Annotated[str, bounded_string(max_length=40, single_line=True)] = ""
    notes: Annotated[str, bounded_string(max_length=400)] = ""
    nested: list[Annotated[str, bounded_string(max_length=8)]] = Field(
        default_factory=list
    )
    loose: Annotated[str, Field(max_length=40), storable_text(single_line=True)] = ""


def _refusal(**fields: Any) -> tuple[tuple[Any, ...], str]:
    with pytest.raises(ValidationError) as caught:
        _Texts(**fields)
    (error,) = caught.value.errors()
    return error["loc"], error["type"]


@pytest.mark.parametrize("field", ["label", "notes", "loose"])
def test_every_bounded_string_refuses_nul_by_field(field: str) -> None:
    assert _refusal(**{field: "a\x00b"}) == ((field,), "text_unstorable")


def test_nested_strings_name_their_position() -> None:
    assert _refusal(nested=["ok", "b\x00"]) == (("nested", 1), "text_unstorable")


@pytest.mark.parametrize(
    "character",
    [
        "\t",
        "\n",
        "\r",
        "\x0b",
        "\x0c",
        "\x01",
        "\x1f",
        "\x7f",
        "\x85",
        "\x9f",
        "\u2028",
        "\u2029",
    ],
)
def test_single_line_text_refuses_controls_and_line_breaks(character: str) -> None:
    assert _refusal(label=f"a{character}b") == (("label",), "text_not_single_line")
    assert _refusal(loose=f"a{character}b") == (("loose",), "text_not_single_line")


def test_multi_line_text_keeps_line_breaks_and_tabs() -> None:
    texts = _Texts(
        label="Ім’я — «лапки» 🌳 \u200d", notes="one\n\ttwo\r\nthree\x0cfour"
    )
    assert texts.label == "Ім’я — «лапки» 🌳 \u200d"
    assert texts.notes == "one\n\ttwo\r\nthree\x0cfour"


def test_storable_text_check_works_outside_models() -> None:
    assert validate_storable_text("a\nb") == "a\nb"
    for value, single_line, message in [
        ("a\x00", False, "NUL or unpaired surrogate"),
        ("a\ud800", False, "NUL or unpaired surrogate"),
        ("x\udfff", True, "NUL or unpaired surrogate"),
        ("a\nb", True, "single line"),
    ]:
        with pytest.raises(ValueError, match=message):
            validate_storable_text(value, single_line=single_line)


def test_unstorable_characters_are_replaced_where_input_is_kept() -> None:
    assert replace_unstorable_text("a\x00b\ud83dc\n") == "a\ufffdb\ufffdc\n"
    assert replace_unstorable_text("a\x00b", "") == "ab"
    # A real surrogate pair is one character in Python and stays.
    assert replace_unstorable_text("🌳") == "🌳"
    assert replace_unstorable_json(
        {
            "name": "x\x00",
            "list": ["\ud800", 1, None],
            "pair": ("a\x00",),
            "bad\x00": "gone",
        }
    ) == {"name": "x\ufffd", "list": ["\ufffd", 1, None], "pair": ("a\ufffd",)}


class _Nullable(StrictRequestModel):
    note: Annotated[str | None, bounded_string(max_length=40)] = "unset"
    label: Annotated[str | None, bounded_string(max_length=40, single_line=True)] = (
        "unset"
    )
    loose: Annotated[str | None, Field(max_length=40), storable_text()] = "unset"


def test_nullable_bounded_strings_take_null_and_blank_and_refuse_nul() -> None:
    assert _Nullable(note=None, label=None, loose=None).model_dump() == {
        "note": None,
        "label": None,
        "loose": None,
    }
    assert _Nullable(note="", label="", loose="").model_dump() == {
        "note": "",
        "label": "",
        "loose": "",
    }
    for field in ("note", "label", "loose"):
        with pytest.raises(ValidationError) as caught:
            _Nullable(**{field: "a\x00"})
        assert [(e["loc"], e["type"]) for e in caught.value.errors()] == [
            ((field,), "text_unstorable")
        ]
