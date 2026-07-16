from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

import pytest

import inator_backend_kit.ids as ids_module
from inator_backend_kit import (
    InvalidEntityId,
    entity_id_parser_for_model,
    parse_entity_id,
    uuid7,
    uuid7_milliseconds,
)
from inator_backend_kit.security import (
    SecurityConfig,
    decode_token,
    make_access_token,
    make_refresh_token,
)


def test_parse_entity_id_preserves_integer_compatibility() -> None:
    assert parse_entity_id(42) == 42
    assert parse_entity_id("0042") == 42
    assert parse_entity_id("-3", kind="int") == -3


def test_parse_entity_id_accepts_uuid_objects_and_strings() -> None:
    value = uuid4()
    assert parse_entity_id(value) is value
    assert parse_entity_id(str(value)) == value
    assert parse_entity_id(value.hex, kind="uuid") == value


@pytest.mark.parametrize("value", [None, True, False, "", "not-an-id", object()])
def test_parse_entity_id_rejects_invalid_values(value: object) -> None:
    with pytest.raises(InvalidEntityId):
        parse_entity_id(value)


def test_explicit_entity_id_kind_does_not_cross_coerce() -> None:
    value = uuid4()
    with pytest.raises(InvalidEntityId):
        parse_entity_id(str(value), kind="int")
    with pytest.raises(InvalidEntityId):
        parse_entity_id("42", kind="uuid")


def test_uuid7_has_rfc_version_variant_and_timestamp() -> None:
    value = uuid7()
    assert isinstance(value, UUID)
    assert value.version == 7
    assert value.variant == "specified in RFC 4122"
    assert abs(uuid7_milliseconds(value) - ids_module.time.time_ns() // 1_000_000) <= 1


def test_uuid7_is_monotonic_within_one_millisecond(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed_milliseconds = 1_700_000_000_123
    monkeypatch.setattr(ids_module.time, "time_ns", lambda: fixed_milliseconds * 1_000_000)
    monkeypatch.setattr(ids_module, "_UUID7_LAST_MILLISECONDS", -1)
    monkeypatch.setattr(ids_module, "_UUID7_LAST_RANDOM", -1)
    monkeypatch.setattr(ids_module.secrets, "randbits", lambda _: 100)

    values = [uuid7() for _ in range(100)]

    assert values == sorted(values)
    assert len(set(values)) == len(values)
    assert {uuid7_milliseconds(value) for value in values} == {fixed_milliseconds}


def test_uuid7_remains_unique_across_threads() -> None:
    with ThreadPoolExecutor(max_workers=8) as executor:
        values = list(executor.map(lambda _: uuid7(), range(2_000)))
    assert len(set(values)) == 2_000


def test_uuid_jwt_subject_round_trip() -> None:
    config = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    user_id = uuid7()

    access = decode_token(config, make_access_token(config, user_id))
    refresh = decode_token(config, make_refresh_token(config, user_id))

    assert access is not None and access["sub"] == str(user_id)
    assert refresh is not None and refresh["sub"] == str(user_id)


def test_entity_id_parser_allows_explicit_custom_parser() -> None:
    parser = entity_id_parser_for_model(object, lambda value: int(str(value), 16))
    assert parser("ff") == 255
