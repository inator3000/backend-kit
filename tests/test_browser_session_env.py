from __future__ import annotations

import re

import pytest

from inator_backend_kit import browser_session_config_from_env


class BrowserSession:
    pass


def build(environ: dict[str, str]):
    return browser_session_config_from_env(
        default_public_origin="https://app.example",
        environ=environ,
        session_model=BrowserSession,
    )


def test_browser_session_env_defaults_to_secure_https() -> None:
    config = build({})

    assert config.public_origin == "https://app.example"
    assert config.secure is True
    assert config.allow_insecure_dev is False
    assert config.session_model is BrowserSession


@pytest.mark.parametrize(
    "origin",
    (
        "http://localhost:5173",
        "http://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://192.168.1.20:8000",
        "http://10.20.30.40",
        "http://healthinator:8000",
        "http://healthinator.local",
        "http://healthinator.lan:9100",
        "http://healthinator.home.arpa",
    ),
)
def test_browser_session_env_allows_explicit_local_http(origin: str) -> None:
    config = build(
        {
            "BROWSER_SESSION_PUBLIC_ORIGIN": origin,
            "BROWSER_SESSION_ALLOW_INSECURE": "1",
        }
    )

    assert config.public_origin == origin
    assert config.secure is False
    assert config.allow_insecure_dev is True


def test_browser_session_env_rejects_http_without_opt_in() -> None:
    with pytest.raises(ValueError, match="ALLOW_INSECURE=1"):
        build({"BROWSER_SESSION_PUBLIC_ORIGIN": "http://192.168.1.20:8000"})


def test_browser_session_env_requires_both_explicit_insecure_settings() -> None:
    with pytest.raises(ValueError, match="explicit BROWSER_SESSION_PUBLIC_ORIGIN"):
        browser_session_config_from_env(
            default_public_origin="http://192.168.1.20:8000",
            environ={"BROWSER_SESSION_ALLOW_INSECURE": "1"},
        )


@pytest.mark.parametrize(
    "origin",
    (
        "http://example.com",
        "https://app.example",
    ),
)
def test_browser_session_env_rejects_insecure_mode_outside_local_http(
    origin: str,
) -> None:
    with pytest.raises(ValueError, match="local/LAN"):
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": origin,
                "BROWSER_SESSION_ALLOW_INSECURE": "true",
            }
        )


def test_browser_session_env_rejects_ambiguous_boolean() -> None:
    with pytest.raises(ValueError, match="explicit boolean"):
        build({"BROWSER_SESSION_ALLOW_INSECURE": "sometimes"})


@pytest.mark.parametrize("origin", ("http://134744072", "http://0x08080808"))
def test_browser_session_env_rejects_numeric_public_host_aliases(origin: str) -> None:
    with pytest.raises(ValueError, match="local/LAN host"):
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": origin,
                "BROWSER_SESSION_ALLOW_INSECURE": "1",
            }
        )


def test_browser_session_env_rejects_public_http_allowed_origin() -> None:
    with pytest.raises(ValueError, match="local/LAN host"):
        browser_session_config_from_env(
            default_public_origin="https://app.example",
            environ={
                "BROWSER_SESSION_PUBLIC_ORIGIN": "http://192.168.1.20:8000",
                "BROWSER_SESSION_ALLOW_INSECURE": "1",
            },
            allowed_origins=("http://evil.example",),
        )


@pytest.mark.parametrize(
    "environ",
    (
        {},
        {"BROWSER_SESSION_PUBLIC_ORIGIN": ""},
        {"BROWSER_SESSION_PUBLIC_ORIGIN": "   "},
    ),
)
def test_browser_session_env_requires_an_origin_without_a_code_default(
    environ: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="BROWSER_SESSION_PUBLIC_ORIGIN is required"):
        browser_session_config_from_env(environ=environ, session_model=BrowserSession)


def test_browser_session_env_names_a_blank_origin_even_with_a_code_default() -> None:
    with pytest.raises(ValueError, match="BROWSER_SESSION_PUBLIC_ORIGIN is required"):
        browser_session_config_from_env(
            default_public_origin="https://app.example",
            environ={"BROWSER_SESSION_PUBLIC_ORIGIN": " "},
            session_model=BrowserSession,
        )


def test_browser_session_env_reads_the_origin_without_a_code_default() -> None:
    config = browser_session_config_from_env(
        environ={"BROWSER_SESSION_PUBLIC_ORIGIN": "https://self-hosted.example"},
        session_model=BrowserSession,
    )

    assert config.public_origin == "https://self-hosted.example"
    assert config.secure is True


@pytest.mark.parametrize("origin", (" https://app.example", "https://app.example\n"))
def test_browser_session_env_names_a_padded_origin(origin: str) -> None:
    with pytest.raises(ValueError, match="BROWSER_SESSION_PUBLIC_ORIGIN must not have"):
        build({"BROWSER_SESSION_PUBLIC_ORIGIN": origin})


def test_browser_session_env_owns_cookie_security_fields() -> None:
    with pytest.raises(TypeError, match="environment owns: secure"):
        browser_session_config_from_env(
            default_public_origin="https://app.example",
            environ={},
            secure=False,
        )


def test_an_app_asking_for_the_removed_body_refresh_mode_does_not_start() -> None:
    # Its cached clients would lose their body refresh silently otherwise.
    with pytest.raises(TypeError, match="allow_legacy_body_refresh"):
        browser_session_config_from_env(
            default_public_origin="https://app.example",
            environ={},
            session_model=BrowserSession,
            allow_legacy_body_refresh=True,
        )


_EXAMPLE_ORIGIN = re.compile(r"e\.g\. (\S+)$")


@pytest.mark.parametrize(
    "value",
    (None, "", " https://app.example", "https://app.example/movies", "app.example"),
)
def test_a_bad_public_origin_names_the_variable_and_a_working_example(
    value: str | None,
) -> None:
    # Five apps carried their own copy of this check only for this message
    # (movieinator A-P3-2); the example it gives must itself be accepted.
    environ = {} if value is None else {"BROWSER_SESSION_PUBLIC_ORIGIN": value}
    with pytest.raises(ValueError) as refused:
        browser_session_config_from_env(environ=environ, session_model=BrowserSession)

    message = str(refused.value)
    assert message.startswith("BROWSER_SESSION_PUBLIC_ORIGIN ")
    example = _EXAMPLE_ORIGIN.search(message)
    assert example is not None
    config = browser_session_config_from_env(
        environ={"BROWSER_SESSION_PUBLIC_ORIGIN": example.group(1)},
        session_model=BrowserSession,
    )
    assert config.public_origin == example.group(1)


def test_other_addresses_come_from_browser_session_allowed_origins() -> None:
    config = browser_session_config_from_env(
        environ={
            "BROWSER_SESSION_PUBLIC_ORIGIN": "http://192.168.31.101:9100",
            "BROWSER_SESSION_ALLOWED_ORIGINS": (
                " http://10.12.255.5:9100 , http://localhost:9100,,"
                "http://192.168.31.101:9100"
            ),
            "BROWSER_SESSION_ALLOW_INSECURE": "1",
        },
        session_model=BrowserSession,
    )

    # The public origin stays the one address for links; the others only
    # pass the origin check.
    assert config.public_origin == "http://192.168.31.101:9100"
    assert set(config.allowed_origins) == {
        "http://10.12.255.5:9100",
        "http://localhost:9100",
        "http://192.168.31.101:9100",
    }


@pytest.mark.parametrize("value", ("", "  ", ","))
def test_empty_browser_session_allowed_origins_adds_none(value: str) -> None:
    config = build({"BROWSER_SESSION_ALLOWED_ORIGINS": value})

    assert config.allowed_origins == ()


def test_https_other_address_is_accepted_and_normalised() -> None:
    config = build(
        {
            "BROWSER_SESSION_PUBLIC_ORIGIN": "https://family.example",
            "BROWSER_SESSION_ALLOWED_ORIGINS": "https://Family.Example.org:443",
        }
    )

    assert config.allowed_origins == ("https://family.example.org",)


def test_allowed_origins_from_code_and_environment_are_joined() -> None:
    config = browser_session_config_from_env(
        environ={
            "BROWSER_SESSION_PUBLIC_ORIGIN": "https://family.example",
            "BROWSER_SESSION_ALLOWED_ORIGINS": "https://second.example",
        },
        session_model=BrowserSession,
        allowed_origins=("https://first.example",),
    )

    assert set(config.allowed_origins) == {
        "https://first.example",
        "https://second.example",
    }


@pytest.mark.parametrize(
    "value",
    ("family.example", "https://family.example/app", "ftp://family.example"),
)
def test_an_invalid_other_address_names_the_variable(value: str) -> None:
    with pytest.raises(ValueError) as refused:
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": "https://family.example",
                "BROWSER_SESSION_ALLOWED_ORIGINS": f"https://ok.example,{value}",
            }
        )

    assert str(refused.value).startswith("BROWSER_SESSION_ALLOWED_ORIGINS ")


def test_an_http_other_address_needs_the_insecure_opt_in() -> None:
    with pytest.raises(ValueError) as refused:
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": "https://family.example",
                "BROWSER_SESSION_ALLOWED_ORIGINS": "http://192.168.1.20:9100",
            }
        )

    message = str(refused.value)
    assert message.startswith("BROWSER_SESSION_ALLOWED_ORIGINS ")
    assert "BROWSER_SESSION_ALLOW_INSECURE=1" in message


def test_a_public_http_other_address_is_refused_even_when_insecure() -> None:
    with pytest.raises(ValueError) as refused:
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": "http://192.168.1.20:9100",
                "BROWSER_SESSION_ALLOWED_ORIGINS": "http://family.example",
                "BROWSER_SESSION_ALLOW_INSECURE": "1",
            }
        )

    message = str(refused.value)
    assert message.startswith("BROWSER_SESSION_ALLOWED_ORIGINS ")
    assert "local/LAN host" in message


@pytest.mark.parametrize(
    "value",
    (
        "http://192.168.31.101:9100,http://10.12.255.5:9100",
        "https://a.example, https://b.example",
    ),
)
def test_two_public_origins_point_at_the_other_variable(value: str) -> None:
    with pytest.raises(ValueError) as refused:
        build(
            {
                "BROWSER_SESSION_PUBLIC_ORIGIN": value,
                "BROWSER_SESSION_ALLOW_INSECURE": "1",
            }
        )

    assert str(refused.value) == (
        "BROWSER_SESSION_PUBLIC_ORIGIN takes one address; put the others in "
        "BROWSER_SESSION_ALLOWED_ORIGINS"
    )
