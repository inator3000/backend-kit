"""Strict environment-variable parsers for application settings.

Every application read booleans, integers and durations from its environment
with its own copy of the same few lines, and the copies drifted: ``on`` meant
true in some applications and was silently ignored in others. These parsers
are the kit's single spelling. Each fails at start-up with a
``RuntimeError`` that names the variable, never at the first request.

An unset variable takes the default; a set but blank or malformed one is an
error, so a typo in a compose file does not quietly fall back. ``environ``
defaults to ``os.environ`` and exists for tests. This module has no transport
dependency.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping

TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
"""Accepted (case-insensitive, trimmed) spellings of true."""

FALSE_VALUES = frozenset({"0", "false", "no", "off"})
"""Accepted (case-insensitive, trimmed) spellings of false."""


def _source(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def parse_bool(name: str, raw: str) -> bool:
    """Parse one boolean value of ``name``; the error names the variable."""

    normalized = raw.strip().lower()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise RuntimeError(f"{name} must be one of 1/0, true/false, yes/no or on/off")


def env_bool(
    name: str,
    default: bool,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """``name`` as a boolean, ``default`` when unset."""

    raw = _source(environ).get(name)
    return default if raw is None else parse_bool(name, raw)


def env_int(
    name: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """``name`` as an integer within ``[minimum, maximum]``, ``default`` when unset."""

    raw = _source(environ).get(name)
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError as error:
        raise RuntimeError(f"{name} must be an integer, got {raw!r}") from error
    if (minimum is not None and value < minimum) or (
        maximum is not None and value > maximum
    ):
        raise RuntimeError(f"{name} must be {_bounds(minimum, maximum)}, got {value}")
    return value


def env_seconds(
    name: str,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> float:
    """``name`` as a finite number of seconds within the bounds, ``default`` when unset."""

    raw = _source(environ).get(name)
    if raw is None:
        return default
    try:
        value = float(raw.strip())
    except ValueError as error:
        raise RuntimeError(f"{name} must be a number of seconds, got {raw!r}") from error
    if (
        not math.isfinite(value)
        or value < minimum
        or (maximum is not None and value > maximum)
    ):
        raise RuntimeError(
            f"{name} must be a number of seconds {_bounds(minimum, maximum)}, "
            f"got {raw!r}"
        )
    return value


def required_env(
    name: str,
    hint: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """``name``'s value, stripped; unset or blank refuses to start with ``hint``."""

    value = _source(environ).get(name, "").strip()
    if not value:
        message = f"{name} is required"
        raise RuntimeError(f"{message}; {hint}" if hint else message)
    return value


def _bounds(minimum: float | None, maximum: float | None) -> str:
    if minimum is not None and maximum is not None:
        return f"between {minimum} and {maximum}"
    if minimum is not None:
        return f"at least {minimum}"
    if maximum is not None:
        return f"at most {maximum}"
    return "a valid value"


__all__ = [
    "FALSE_VALUES",
    "TRUE_VALUES",
    "env_bool",
    "env_int",
    "env_seconds",
    "parse_bool",
    "required_env",
]
