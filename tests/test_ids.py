from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4, uuid7 as stdlib_uuid7

import pytest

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


@pytest.mark.parametrize(
    "spelling", ["+7", " 7", "7 ", "7\n", "\u0667", "\uff17", "1_000"]
)
def test_an_integer_id_has_one_spelling_besides_leading_zeros(spelling: str) -> None:
    with pytest.raises(InvalidEntityId):
        parse_entity_id(spelling)
    with pytest.raises(InvalidEntityId):
        parse_entity_id(spelling, kind="int")


def test_parse_entity_id_accepts_uuid_objects_and_strings() -> None:
    value = uuid4()
    assert parse_entity_id(value) is value
    assert parse_entity_id(str(value)) == value
    assert parse_entity_id(str(value), kind="uuid") == value


def test_a_uuid_id_is_read_in_either_case() -> None:
    # RFC 9562 makes the hex digits case-insensitive on input; the id is
    # always written back in lower case.
    value = uuid4()
    assert parse_entity_id(str(value).upper()) == value
    assert parse_entity_id(str(value).upper(), kind="uuid") == value


_UUID = "0193a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b"


@pytest.mark.parametrize(
    "spelling",
    [
        f" {_UUID}",
        f"{_UUID} ",
        f"{_UUID}\n",
        f"{{{_UUID}}}",
        f"urn:uuid:{_UUID}",
        _UUID.replace("-", ""),
        _UUID.replace("-", "", 1),
    ],
)
def test_a_uuid_id_has_one_spelling_besides_case(spelling: str) -> None:
    with pytest.raises(InvalidEntityId):
        parse_entity_id(spelling)
    with pytest.raises(InvalidEntityId):
        parse_entity_id(spelling, kind="uuid")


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
    before = time.time_ns() // 1_000_000
    value = uuid7()
    after = time.time_ns() // 1_000_000
    assert uuid7 is stdlib_uuid7
    assert isinstance(value, UUID)
    assert value.version == 7
    assert value.variant == "specified in RFC 4122"
    assert uuid7_milliseconds(value) == value.time
    assert before <= value.time <= after


def test_uuid7_is_monotonic() -> None:
    values = [uuid7() for _ in range(1_000)]

    assert values == sorted(values)
    assert len(set(values)) == len(values)


def test_uuid7_milliseconds_rejects_other_uuid_versions() -> None:
    with pytest.raises(ValueError, match="Expected a UUIDv7 value"):
        uuid7_milliseconds(uuid4())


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
    assert "jti" not in refresh


def test_rotated_refresh_tokens_are_unique_within_one_timestamp_second() -> None:
    config = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    first = make_refresh_token(config, "7", rotate=True)
    second = make_refresh_token(config, "7", rotate=True)

    assert first != second
    first_payload = decode_token(config, first)
    second_payload = decode_token(config, second)
    assert first_payload is not None and first_payload["jti"]
    assert second_payload is not None and second_payload["jti"]
    assert first_payload["jti"] != second_payload["jti"]


def test_stateful_refresh_token_carries_explicit_family_and_token_ids() -> None:
    config = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    token = make_refresh_token(
        config,
        "7",
        token_id="current-token-id",
        session_id="019f8620-12f2-7039-8c21-ca2d0a4535c1",
    )

    decoded = decode_token(config, token)
    assert decoded is not None
    assert decoded["jti"] == "current-token-id"
    assert decoded["sid"] == "019f8620-12f2-7039-8c21-ca2d0a4535c1"

    with pytest.raises(ValueError, match="requires a token ID"):
        make_refresh_token(config, "7", session_id="session-id")


def test_stateful_refresh_token_accepts_absolute_family_expiry() -> None:
    config = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long")
    expires_at = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
    token = make_refresh_token(
        config,
        "7",
        token_id="current-token-id",
        session_id="019f8620-12f2-7039-8c21-ca2d0a4535c1",
        expires_at=expires_at,
    )

    decoded = decode_token(config, token)
    assert decoded is not None
    assert decoded["exp"] == int(expires_at.timestamp())

    with pytest.raises(ValueError, match="timezone"):
        make_refresh_token(
            config,
            "7",
            token_id="current-token-id",
            session_id="019f8620-12f2-7039-8c21-ca2d0a4535c1",
            expires_at=expires_at.replace(tzinfo=None),
        )


def test_entity_id_parser_allows_explicit_custom_parser() -> None:
    parser = entity_id_parser_for_model(object, lambda value: int(str(value), 16))
    assert parser("ff") == 255
