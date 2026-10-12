from __future__ import annotations

import pytest

from inator_backend_kit import (
    SecurityConfig,
    decode_token,
    make_access_token,
    security_config_from_env,
    uuid7,
)


SECRET = "test-secret-that-is-at-least-32-bytes-long"


def access_lifetime_seconds(config: SecurityConfig) -> int:
    claims = decode_token(config, make_access_token(config, uuid7()))
    assert claims is not None
    return claims["exp"] - claims["iat"]


@pytest.fixture
def jwt_environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("JWT_SECRET", SECRET)
    for name in ("JWT_ACCESS_TTL_MIN", "JWT_REFRESH_TTL_DAYS", "JWT_ALGORITHM"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_access_tokens_live_ten_minutes_by_default(
    jwt_environment: pytest.MonkeyPatch,
) -> None:
    assert access_lifetime_seconds(security_config_from_env()) == 10 * 60
    assert access_lifetime_seconds(SecurityConfig(secret=SECRET)) == 10 * 60


def test_access_token_lifetime_follows_the_environment(
    jwt_environment: pytest.MonkeyPatch,
) -> None:
    jwt_environment.setenv("JWT_ACCESS_TTL_MIN", "25")

    assert access_lifetime_seconds(security_config_from_env()) == 25 * 60


@pytest.mark.parametrize("value", ("ten", "", "10.5"))
def test_access_token_lifetime_must_be_an_integer(
    jwt_environment: pytest.MonkeyPatch,
    value: str,
) -> None:
    jwt_environment.setenv("JWT_ACCESS_TTL_MIN", value)

    with pytest.raises(RuntimeError, match="JWT_ACCESS_TTL_MIN"):
        security_config_from_env()


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("JWT_ACCESS_TTL_MIN", "0"),
        ("JWT_ACCESS_TTL_MIN", "-5"),
        ("JWT_REFRESH_TTL_DAYS", "0"),
        ("JWT_REFRESH_TTL_DAYS", "-1"),
    ),
)
def test_token_lifetimes_must_be_positive(
    jwt_environment: pytest.MonkeyPatch,
    name: str,
    value: str,
) -> None:
    # A zero or negative lifetime issues tokens that are expired on arrival,
    # so every sign-in would look like a broken session instead of a bad setting.
    jwt_environment.setenv(name, value)

    with pytest.raises(RuntimeError, match=name):
        security_config_from_env()


@pytest.mark.parametrize("secret", ("sh0rt-secret", "q" * 31, "é" * 15))
def test_a_short_jwt_secret_refuses_to_start(
    jwt_environment: pytest.MonkeyPatch, secret: str
) -> None:
    # A short HS256 secret can be brute-forced offline from any one token,
    # after which every token can be forged. The error must not echo it.
    jwt_environment.setenv("JWT_SECRET", secret)

    with pytest.raises(RuntimeError, match="at least 32 bytes") as raised:
        security_config_from_env()
    assert secret not in str(raised.value)


def test_a_32_byte_jwt_secret_is_enough(jwt_environment: pytest.MonkeyPatch) -> None:
    jwt_environment.setenv("JWT_SECRET", "s" * 32)

    assert security_config_from_env().secret == "s" * 32


@pytest.mark.parametrize("algorithm", ("HS256", "HS384", "HS512"))
def test_hmac_algorithms_are_accepted(
    jwt_environment: pytest.MonkeyPatch,
    algorithm: str,
) -> None:
    jwt_environment.setenv("JWT_ALGORITHM", algorithm)
    # RFC 7518 3.2: a key as long as the hash; HS512 needs 64 bytes.
    jwt_environment.setenv("JWT_SECRET", "k" * 64)

    config = security_config_from_env()

    assert decode_token(config, make_access_token(config, uuid7())) is not None


@pytest.mark.parametrize("algorithm", ("RS256", "none", "hs256", "", "ES256"))
def test_an_algorithm_the_secret_cannot_sign_refuses_to_start(
    jwt_environment: pytest.MonkeyPatch,
    algorithm: str,
) -> None:
    # The kit signs with one shared secret. Any other value used to start
    # fine and then answer every sign-in with a 500 or a 401.
    jwt_environment.setenv("JWT_ALGORITHM", algorithm)

    with pytest.raises(RuntimeError, match="JWT_ALGORITHM"):
        security_config_from_env()
