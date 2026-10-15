"""``inator_backend_kit.env``: one spelling for boolean, integer and duration settings.

Applications carried their own copies and they drifted (``on`` meant true in
four applications and was ignored in two). Each case reads a setting the way
an application does and checks the value, or that start-up fails naming the
variable.
"""

from __future__ import annotations

import pytest

from inator_backend_kit import (
    EngineConfig,
    engine_config_from_env,
    env_bool,
    env_int,
    env_seconds,
    required_env,
)


@pytest.mark.parametrize("raw", ["1", "true", "YES", " on ", "True"])
def test_true_spellings(raw: str) -> None:
    assert env_bool("FLAG", False, environ={"FLAG": raw}) is True


@pytest.mark.parametrize("raw", ["0", "false", "NO", " off "])
def test_false_spellings(raw: str) -> None:
    assert env_bool("FLAG", True, environ={"FLAG": raw}) is False


@pytest.mark.parametrize("default", [True, False])
def test_an_unset_flag_takes_the_default(default: bool) -> None:
    assert env_bool("FLAG", default, environ={}) is default


@pytest.mark.parametrize("raw", ["", "enabled", "2", "y"])
def test_a_set_but_unreadable_flag_refuses_to_start(raw: str) -> None:
    # A typo must not fall back to the default silently.
    with pytest.raises(RuntimeError, match="FLAG"):
        env_bool("FLAG", True, environ={"FLAG": raw})


def test_integers_respect_their_bounds() -> None:
    assert env_int("N", 5, environ={}) == 5
    assert env_int("N", 5, minimum=1, maximum=10, environ={"N": " 7 "}) == 7
    for raw in ("0", "11", "seven", "", "7.5"):
        with pytest.raises(RuntimeError, match="N"):
            env_int("N", 5, minimum=1, maximum=10, environ={"N": raw})


def test_seconds_are_finite_and_within_bounds() -> None:
    assert env_seconds("T", 2.5, environ={}) == 2.5
    assert env_seconds("T", 2.5, environ={"T": "0.25"}) == 0.25
    for raw in ("-1", "nan", "inf", "soon", ""):
        with pytest.raises(RuntimeError, match="T"):
            env_seconds("T", 2.5, environ={"T": raw})
    with pytest.raises(RuntimeError, match="T"):
        env_seconds("T", 2.5, maximum=10, environ={"T": "11"})


def test_a_required_value_is_stripped_and_blank_refuses_with_the_hint() -> None:
    assert required_env("URL", environ={"URL": " https://x.test "}) == "https://x.test"
    for environ in ({}, {"URL": "  "}):
        with pytest.raises(RuntimeError, match="URL is required; set it"):
            required_env("URL", "set it", environ=environ)


def test_engine_settings_bound_both_timeouts_by_default() -> None:
    # EngineConfig() leaves both timeouts to the server; three applications
    # never set them, so one runaway query could hold a connection forever.
    config = engine_config_from_env(environ={})

    assert config.statement_timeout_seconds == 60
    assert config.idle_in_transaction_session_timeout_seconds == 300
    assert (config.pool_size, config.max_overflow) == (20, 10)


def test_engine_settings_follow_the_environment() -> None:
    config = engine_config_from_env(
        environ={
            "DB_POOL_SIZE": "5",
            "DB_MAX_OVERFLOW": "0",
            "DB_STATEMENT_TIMEOUT_SECONDS": "30",
            "DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "0",
        },
        pool_recycle_seconds=600,
    )

    assert (config.pool_size, config.max_overflow) == (5, 0)
    assert config.statement_timeout_seconds == 30
    # 0 means "no timeout", as PostgreSQL reads it.
    assert config.idle_in_transaction_session_timeout_seconds is None
    assert config.pool_recycle_seconds == 600
    assert EngineConfig().statement_timeout_seconds is None


def test_application_defaults_apply_when_the_environment_is_silent() -> None:
    # An application with a small pool and short timeouts used to re-parse
    # all four variables itself; its defaults now go to the kit's reader.
    defaults = {
        "pool_size": 5,
        "max_overflow": 5,
        "statement_timeout_seconds": 30,
        "idle_in_transaction_session_timeout_seconds": 60,
    }

    config = engine_config_from_env(environ={}, defaults=defaults)

    assert (config.pool_size, config.max_overflow) == (5, 5)
    assert config.statement_timeout_seconds == 30
    assert config.idle_in_transaction_session_timeout_seconds == 60


def test_the_environment_overrides_application_defaults() -> None:
    config = engine_config_from_env(
        environ={"DB_POOL_SIZE": "12", "DB_STATEMENT_TIMEOUT_SECONDS": "0"},
        defaults={"pool_size": 5, "statement_timeout_seconds": 30},
    )

    assert config.pool_size == 12
    # 0 in the environment still leaves the server's setting.
    assert config.statement_timeout_seconds is None
    # A setting the application did not name keeps the kit's default.
    assert config.max_overflow == 10
    assert config.idle_in_transaction_session_timeout_seconds == 300


def test_a_none_timeout_default_leaves_the_server_setting_unless_set() -> None:
    defaults = {"idle_in_transaction_session_timeout_seconds": None}

    unset = engine_config_from_env(environ={}, defaults=defaults)
    chosen = engine_config_from_env(
        environ={"DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "45"}, defaults=defaults
    )

    assert unset.idle_in_transaction_session_timeout_seconds is None
    assert chosen.idle_in_transaction_session_timeout_seconds == 45


def test_keyword_overrides_still_win_over_environment_and_defaults() -> None:
    config = engine_config_from_env(
        environ={"DB_POOL_SIZE": "12"}, defaults={"pool_size": 5}, pool_size=3
    )

    assert config.pool_size == 3


@pytest.mark.parametrize(
    ("defaults", "error"),
    [
        ({"pool_recycle_seconds": 600}, TypeError),
        ({"pool_size": 0}, ValueError),
        ({"statement_timeout_seconds": -1}, ValueError),
    ],
)
def test_defaults_that_are_not_environment_settings_or_invalid_are_refused(
    defaults: dict[str, object], error: type[Exception]
) -> None:
    # Refused even when the variable is set, so a bad default cannot hide
    # until a deployment leaves the variable out.
    with pytest.raises(error):
        engine_config_from_env(
            environ={"DB_POOL_SIZE": "4", "DB_STATEMENT_TIMEOUT_SECONDS": "9"},
            defaults=defaults,
        )


@pytest.mark.parametrize(
    ("name", "raw"),
    [
        ("DB_POOL_SIZE", "0"),
        ("DB_MAX_OVERFLOW", "-1"),
        ("DB_STATEMENT_TIMEOUT_SECONDS", "-5"),
        ("DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", "forever"),
        ("DB_STATEMENT_TIMEOUT_SECONDS", "9999999"),
    ],
)
def test_bad_engine_settings_refuse_to_start(name: str, raw: str) -> None:
    with pytest.raises(RuntimeError, match=name):
        engine_config_from_env(environ={name: raw})
