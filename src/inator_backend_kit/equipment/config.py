"""Settings as submitted, checked against the manifest and split for storage.

The kit checks every submitted setting against its :class:`ConfigField`
before the provider's own ``validate_config`` sees it. A secret setting
left out or blank keeps the stored value; ``clear_secrets`` removes one.
:func:`scrub_secrets` masks every stored secret in a text the kit is about
to answer or log, whoever wrote it.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterable, Mapping
from typing import Any

from ..validation import validate_json_size, validate_storable_text
from .errors import EquipmentConfigError
from .manifest import ConfigField, FieldType, FieldValue, ProviderManifest

SECRET_MASK = "••••••"
"""What :func:`scrub_secrets` writes in place of a secret."""

CONFIG_MAX_BYTES = 32 * 1024
"""The largest stored configuration, as compact JSON."""

REQUIRED = "Required"
NOT_A_SETTING = "Not a setting of this provider"
NOT_A_SECRET = "Only a secret setting can be removed"
SET_OR_REMOVE = "Enter a new value or remove the stored one, not both"


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def secret_left_unchanged(value: object) -> bool:
    """True when a submitted secret asks to keep the stored one: left out,
    blank, or the mask an answer showed in its place (a form sent back)."""

    return _blank(value) or (isinstance(value, str) and value.strip() == SECRET_MASK)


def coerce_field_value(field: ConfigField, value: object) -> FieldValue:
    """``value`` as ``field`` stores it; ``ValueError`` says what is wrong."""

    match field.type:
        case FieldType.STRING | FieldType.TEXT:
            if not isinstance(value, str):
                raise ValueError("Must be text")
            text = value.strip()
            try:
                validate_storable_text(text, single_line=field.type is FieldType.STRING)
            except ValueError:
                raise ValueError(
                    "Must be one line of text"
                    if field.type is FieldType.STRING
                    else "Contains characters that cannot be stored"
                ) from None
            if len(text) > field.text_limit:
                raise ValueError(f"Must be at most {field.text_limit} characters")
            return text
        case FieldType.INTEGER:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError("Must be a whole number")
            if isinstance(value, float):
                if not (math.isfinite(value) and value.is_integer()):
                    raise ValueError("Must be a whole number")
                value = int(value)
            return _bounded(field, value)
        case FieldType.NUMBER:
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
            ):
                raise ValueError("Must be a number")
            return _bounded(field, value)
        case FieldType.BOOLEAN:
            if not isinstance(value, bool):
                raise ValueError("Must be on or off")
            return value
        case FieldType.SELECT:
            if not isinstance(value, str) or value not in {
                option.value for option in field.options
            }:
                raise ValueError("Choose one of the options")
            return value
    raise ValueError("Unsupported setting type")  # pragma: no cover


def _bounded(field: ConfigField, value: int | float) -> int | float:
    if field.minimum is not None and value < field.minimum:
        raise ValueError(f"Must be at least {field.minimum:g}")
    if field.maximum is not None and value > field.maximum:
        raise ValueError(f"Must be at most {field.maximum:g}")
    return value


def merge_submitted_config(
    manifest: ProviderManifest,
    submitted: Mapping[str, Any],
    *,
    stored_secrets: Mapping[str, str] | None = None,
    clear_secrets: Collection[str] = (),
) -> dict[str, Any]:
    """The full configuration ``submitted`` asks for, secrets included.

    A non-secret setting left out takes its default (a PUT replaces the
    settings); a secret one left out, blank or sent back as
    :data:`SECRET_MASK` keeps its value in ``stored_secrets`` unless
    ``clear_secrets`` names it. Raises
    :class:`EquipmentConfigError` with every refused field.
    """

    errors: dict[str, str] = {}
    stored = dict(stored_secrets or {})
    clear = set(clear_secrets)
    known = {item.key for item in manifest.fields}
    values: dict[str, Any] = {}

    for key, value in submitted.items():
        if key not in known:
            if manifest.extra_config:
                values[key] = value
            else:
                errors[key] = NOT_A_SETTING
    for key in sorted(clear):
        field = manifest.field(key)
        if field is None or not field.secret:
            errors[key] = NOT_A_SECRET
        elif not secret_left_unchanged(submitted.get(key)):
            errors[key] = SET_OR_REMOVE

    for field in manifest.fields:
        if field.key in errors:
            continue
        raw = submitted.get(field.key)
        if field.secret and secret_left_unchanged(raw):
            raw = None
        if not _blank(raw):
            try:
                values[field.key] = coerce_field_value(field, raw)
            except ValueError as error:
                errors[field.key] = str(error)
                continue
        elif field.secret:
            if field.key not in clear and field.key in stored:
                values[field.key] = stored[field.key]
        elif field.default is not None:
            values[field.key] = field.default
        if field.required and field.key not in values:
            errors[field.key] = REQUIRED

    if errors:
        raise EquipmentConfigError(fields=errors)
    return values


def split_config(
    manifest: ProviderManifest, config: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """``(settings, secrets)``: the secret fields apart from everything else."""

    secret_keys = manifest.secret_keys
    public: dict[str, Any] = {}
    secrets: dict[str, str] = {}
    for key, value in config.items():
        if key in secret_keys:
            if value is None or value == "":
                continue
            if not isinstance(value, str):
                raise TypeError(f"Provider {manifest.id!r} returned a non-text secret")
            secrets[key] = value
        else:
            public[key] = value
    try:
        validate_json_size(public, max_bytes=CONFIG_MAX_BYTES)
    except ValueError:
        raise EquipmentConfigError(
            f"The settings must be JSON of at most {CONFIG_MAX_BYTES} bytes"
        ) from None
    return public, secrets


def scrub_secrets(value: Any, secrets: Iterable[str]) -> Any:
    """``value`` with every occurrence of a secret replaced by :data:`SECRET_MASK`.

    Walks strings inside mappings, lists and tuples, keys included: give it
    what a provider wrote, not an answer whose own keys a client reads.
    """

    ordered = sorted({item for item in secrets if item}, key=len, reverse=True)
    if not ordered:
        return value
    return _scrub(value, ordered)


def _scrub(value: Any, ordered: list[str]) -> Any:
    if isinstance(value, str):
        for secret in ordered:
            if secret in value:
                value = value.replace(secret, SECRET_MASK)
        return value
    if isinstance(value, Mapping):
        return {_scrub(key, ordered): _scrub(item, ordered) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(item, ordered) for item in value]
    return value


__all__ = [
    "CONFIG_MAX_BYTES",
    "SECRET_MASK",
    "coerce_field_value",
    "merge_submitted_config",
    "scrub_secrets",
    "split_config",
]
