"""Keyed secret hashing: the stored-hash format and the pepper contract."""

from __future__ import annotations

import logging

import pytest

from inator_backend_kit import (
    generate_secret,
    hash_secret,
    pepper_from_env,
    require_pepper,
)
from inator_backend_kit import security

PEPPER = "golden-vector-pepper-0123456789abcdef"


@pytest.fixture(autouse=True)
def _fresh_fallback_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_warned_pepper_fallbacks", set())


@pytest.mark.parametrize(
    ("secret", "domain", "expected"),
    [
        # Computed with steaminator3000's backend/app/infrastructure/security/
        # tokens.py (identical to cheatinator3000's). Applications store these
        # digests, so a change here strands every issued credential.
        (
            "sfa_Zm9vYmFyLWFnZW50LWNyZWRlbnRpYWwtdmVjdG9y",
            "farm-agent-credential-v1",
            "57508582d1b88dd177c7f9ab325ed5d0d651fc85c63c0c562ac51203e2affede",
        ),
        (
            "live-ticket-ü",
            "live-ticket-v1",
            "24008a1c13aad8c1e4955f5a7077e6277f051a415a415a6fead935a0ea0c507e",
        ),
    ],
)
def test_hash_secret_matches_hashes_the_applications_already_store(
    secret: str, domain: str, expected: str
) -> None:
    assert hash_secret(secret, PEPPER, pepper_name="PEPPER", domain=domain) == expected


def test_the_domain_separates_secrets_hashed_under_one_pepper() -> None:
    secret = generate_secret("x_")

    assert hash_secret(
        secret, PEPPER, pepper_name="PEPPER", domain="agent"
    ) != hash_secret(secret, PEPPER, pepper_name="PEPPER", domain="ticket")


def test_a_domain_with_a_nul_byte_is_refused() -> None:
    # "a\0b" + "\0" + "c" would equal "a" + "\0" + "b\0c".
    with pytest.raises(ValueError, match="NUL"):
        hash_secret("c", PEPPER, pepper_name="PEPPER", domain="a\0b")


def test_generate_secret_is_prefixed_and_unpredictable() -> None:
    first, second = generate_secret("sfa_"), generate_secret("sfa_")

    assert first.startswith("sfa_") and second.startswith("sfa_")
    assert first != second
    assert len(first) == len("sfa_") + 43


@pytest.mark.parametrize("pepper", ["", "x" * 31])
def test_a_short_pepper_is_refused(pepper: str) -> None:
    with pytest.raises(RuntimeError, match="AGENT_PEPPER must be configured"):
        require_pepper(pepper, name="AGENT_PEPPER")
    with pytest.raises(RuntimeError, match="AGENT_PEPPER"):
        hash_secret("s", pepper, pepper_name="AGENT_PEPPER", domain="d")
    with pytest.raises(RuntimeError, match="AGENT_PEPPER"):
        pepper_from_env("AGENT_PEPPER", environ={"AGENT_PEPPER": pepper})


def test_a_pepper_of_exactly_the_minimum_length_is_accepted() -> None:
    assert require_pepper("x" * 32, name="AGENT_PEPPER") == b"x" * 32


def test_pepper_from_env_reads_the_named_variable_without_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=security.__name__)

    pepper = pepper_from_env(
        "AGENT_PEPPER",
        fallback="JWT_SECRET",
        environ={"AGENT_PEPPER": PEPPER, "JWT_SECRET": "j" * 40},
    )

    assert pepper == PEPPER
    assert caplog.records == []


def test_pepper_from_env_without_a_fallback_requires_the_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AGENT_PEPPER", raising=False)
    monkeypatch.setenv("JWT_SECRET", "j" * 40)

    with pytest.raises(RuntimeError, match="AGENT_PEPPER must be configured"):
        pepper_from_env("AGENT_PEPPER")


def test_the_fallback_is_used_and_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=security.__name__)
    environ = {"JWT_SECRET": "j" * 40}

    first = pepper_from_env("AGENT_PEPPER", fallback="JWT_SECRET", environ=environ)
    second = pepper_from_env("AGENT_PEPPER", fallback="JWT_SECRET", environ=environ)

    assert first == second == "j" * 40
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "AGENT_PEPPER is not set" in message
    assert "Rotating JWT_SECRET" in message


def test_a_short_fallback_is_refused_and_names_both_variables() -> None:
    with pytest.raises(RuntimeError, match="AGENT_PEPPER .*JWT_SECRET"):
        pepper_from_env(
            "AGENT_PEPPER", fallback="JWT_SECRET", environ={"JWT_SECRET": "short"}
        )
