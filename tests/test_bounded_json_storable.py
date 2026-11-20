"""A ``bounded_json`` value refuses text no database can store, like a string."""

from __future__ import annotations

from typing import Annotated, Any

import pytest
from pydantic import ValidationError

from inator_backend_kit.validation import (
    StrictRequestModel,
    bounded_json,
    replace_unstorable_json,
)


class MetadataIn(StrictRequestModel):
    metadata: Annotated[dict[str, Any], bounded_json(max_bytes=1024)]


@pytest.mark.parametrize(
    "metadata",
    [
        {"note": "a\x00b"},
        {"tags": ["ok", "x\x00"]},
        {"nested": {"deeper": [{"value": "\x00"}]}},
        {"key\x00": 1},
        {"note": "half \ud800"},
    ],
)
def test_unstorable_text_anywhere_in_the_value_is_a_text_unstorable_422(
    metadata: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError) as caught:
        MetadataIn(metadata=metadata)

    errors = caught.value.errors()
    assert [error["type"] for error in errors] == ["text_unstorable"]
    assert errors[0]["loc"][0] == "metadata"


def test_storable_json_and_its_size_bound_are_unchanged() -> None:
    accepted = MetadataIn(metadata={"note": "line\nbreak\ttab", "n": [1, 2.5, None]})
    assert accepted.metadata["note"] == "line\nbreak\ttab"
    with pytest.raises(ValidationError):
        MetadataIn(metadata={"note": "x" * 2048})


def test_an_endpoint_that_cleans_the_value_can_still_take_it() -> None:
    class KeptMetadataIn(StrictRequestModel):
        metadata: Annotated[
            dict[str, Any], bounded_json(max_bytes=1024, storable=False)
        ]

    kept = KeptMetadataIn(metadata={"note": "a\x00b", "bad\x00key": 1})
    assert replace_unstorable_json(kept.metadata) == {"note": "a�b"}


def test_a_value_nested_deeper_than_the_recursion_limit_is_still_checked() -> None:
    nested: Any = ["\x00"]
    for _ in range(5000):
        nested = [nested]
    class DeepIn(StrictRequestModel):
        value: Annotated[list[Any], bounded_json(max_bytes=65536)]

    with pytest.raises(ValidationError) as caught:
        DeepIn(value=nested)
    assert [error["type"] for error in caught.value.errors()] == ["text_unstorable"]


def test_a_value_that_contains_itself_is_refused_not_walked_forever() -> None:
    cyclic: dict[str, Any] = {"note": "ok"}
    cyclic["self"] = cyclic
    shared = ["a\x00b"]
    with pytest.raises(ValidationError) as caught:
        MetadataIn(metadata=cyclic)
    assert "JSON serializable" in str(caught.value)
    with pytest.raises(ValidationError) as caught:
        MetadataIn(metadata={"one": shared, "two": shared})
    assert [error["type"] for error in caught.value.errors()] == ["text_unstorable"]
