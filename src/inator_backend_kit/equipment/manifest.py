"""What a provider declares about itself: its settings and capabilities.

A provider's manifest is everything a client needs to offer it: a label, a
description and the settings form. Each setting is a :class:`ConfigField`;
the kit validates submitted values against the fields before the provider's
own ``validate_config`` hook sees them, and a ``secret`` field is stored
apart from the rest and never answered by any route.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*$")
_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_ID_MAX_LENGTH = 64
DEFAULT_STRING_MAX_LENGTH = 255
DEFAULT_TEXT_MAX_LENGTH = 4000
DEFAULT_STALE_AFTER_SECONDS = 30.0

FieldValue = str | int | float | bool
"""The scalar a setting holds."""


class FieldType(StrEnum):
    """How a setting is typed in and stored."""

    STRING = "string"
    """One line of text."""
    TEXT = "text"
    """Several lines of text."""
    INTEGER = "integer"
    NUMBER = "number"
    BOOLEAN = "boolean"
    SELECT = "select"
    """One of ``options``; stored as the option's ``value``."""


_TEXT_TYPES = frozenset({FieldType.STRING, FieldType.TEXT})


@dataclass(frozen=True, slots=True)
class FieldOption:
    """One choice of a ``select`` field."""

    value: str
    label: str

    def __post_init__(self) -> None:
        if not isinstance(self.value, str) or not self.value:
            raise ValueError("A field option needs a non-empty string value")
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"Field option {self.value!r} needs a label")


@dataclass(frozen=True, slots=True)
class ConfigField:
    """One setting of a provider.

    ``key`` names it in the stored configuration and the request body.
    ``secret`` (text fields only) keeps it out of every answer: a client
    sees only that a value is stored, and an update that leaves it out or
    blank keeps the stored one. ``default`` fills a value the request left
    out; a secret has none. ``minimum`` and ``maximum`` bound a number,
    ``max_length`` a text.
    """

    key: str
    label: str
    type: FieldType = FieldType.STRING
    help: str | None = None
    required: bool = False
    secret: bool = False
    default: FieldValue | None = None
    options: tuple[FieldOption, ...] = ()
    placeholder: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    max_length: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not _KEY_PATTERN.fullmatch(self.key):
            raise ValueError(
                f"Config field key {self.key!r} must be a lowercase identifier"
            )
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"Config field {self.key!r} needs a label")
        object.__setattr__(self, "type", FieldType(self.type))
        object.__setattr__(self, "options", tuple(self.options))
        if self.secret and self.type not in _TEXT_TYPES:
            raise ValueError(f"Secret field {self.key!r} must be a string or text field")
        if self.secret and self.default is not None:
            raise ValueError(f"Secret field {self.key!r} cannot have a default")
        if self.type is FieldType.SELECT:
            if not self.options:
                raise ValueError(f"Select field {self.key!r} needs options")
            values = [option.value for option in self.options]
            if len(set(values)) != len(values):
                raise ValueError(f"Select field {self.key!r} repeats an option value")
        elif self.options:
            raise ValueError(f"Only a select field has options ({self.key!r})")
        if self.max_length is not None:
            if self.type not in _TEXT_TYPES:
                raise ValueError(f"Only a text field has max_length ({self.key!r})")
            if isinstance(self.max_length, bool) or self.max_length < 1:
                raise ValueError(f"max_length of {self.key!r} must be positive")
        for bound in ("minimum", "maximum"):
            value = getattr(self, bound)
            if value is None:
                continue
            if self.type not in (FieldType.INTEGER, FieldType.NUMBER):
                raise ValueError(f"Only a number field has a {bound} ({self.key!r})")
            if isinstance(value, bool) or not math.isfinite(value):
                raise ValueError(f"{bound} of {self.key!r} must be a finite number")
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError(f"minimum of {self.key!r} is above its maximum")
        if self.default is not None:
            from .config import coerce_field_value

            try:
                coerce_field_value(self, self.default)
            except ValueError as error:
                raise ValueError(
                    f"Default of {self.key!r} is not a valid value: {error}"
                ) from None

    @property
    def text_limit(self) -> int:
        """The longest text the field takes."""

        if self.max_length is not None:
            return self.max_length
        return (
            DEFAULT_TEXT_MAX_LENGTH
            if self.type is FieldType.TEXT
            else DEFAULT_STRING_MAX_LENGTH
        )

    def as_json(self) -> dict[str, Any]:
        """The field as the manifest route answers it."""

        result: dict[str, Any] = {
            "key": self.key,
            "label": self.label,
            "type": self.type.value,
            "help": self.help,
            "required": self.required,
            "secret": self.secret,
            "default": self.default,
            "options": [
                {"value": option.value, "label": option.label} for option in self.options
            ],
            "placeholder": self.placeholder,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "max_length": self.text_limit if self.type in _TEXT_TYPES else None,
        }
        return result


@dataclass(frozen=True, slots=True)
class ProviderManifest:
    """A provider's identity, settings form and capabilities.

    ``id`` is stored with every piece of equipment and must never change.
    ``kind`` is a short word for what the device is ("treadmill", "coffee
    machine"); a client picks an icon by it. ``capabilities`` are free words
    the application gives meaning to ("telemetry", "brew"). ``extra_config``
    lets the request carry keys that are not ``fields``: the kit passes them
    to the provider's ``validate_config`` unchecked and stores what it
    returns, for an application whose settings do not fit a flat form.
    ``stale_after_seconds`` is how old the reported state may be before the
    diagnostics call it stale. ``extensions`` is published as is, under
    ``extensions`` of the manifest route: application-specific data a client
    of that application reads.
    """

    id: str
    label: str
    description: str = ""
    kind: str = "device"
    fields: tuple[ConfigField, ...] = ()
    capabilities: frozenset[str] = frozenset()
    extra_config: bool = False
    stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS
    extensions: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.id, str)
            or len(self.id) > _ID_MAX_LENGTH
            or not _ID_PATTERN.fullmatch(self.id)
        ):
            raise ValueError(
                f"Provider id {self.id!r} must be a lowercase dotted/dashed "
                f"identifier of at most {_ID_MAX_LENGTH} characters"
            )
        if not isinstance(self.label, str) or not self.label.strip():
            raise ValueError(f"Provider {self.id!r} needs a label")
        fields = tuple(self.fields)
        keys = [item.key for item in fields]
        if len(set(keys)) != len(keys):
            raise ValueError(f"Provider {self.id!r} repeats a config field key")
        object.__setattr__(self, "fields", fields)
        capabilities = frozenset(self.capabilities)
        if any(not isinstance(item, str) or not item for item in capabilities):
            raise ValueError(f"Capabilities of {self.id!r} must be non-empty strings")
        object.__setattr__(self, "capabilities", capabilities)
        if isinstance(self.stale_after_seconds, bool) or not (
            self.stale_after_seconds > 0 and math.isfinite(self.stale_after_seconds)
        ):
            raise ValueError(f"stale_after_seconds of {self.id!r} must be positive")
        if not isinstance(self.extensions, Mapping):
            raise TypeError(f"extensions of {self.id!r} must be a mapping")
        object.__setattr__(self, "extensions", MappingProxyType(dict(self.extensions)))

    def field(self, key: str) -> ConfigField | None:
        return next((item for item in self.fields if item.key == key), None)

    @property
    def secret_keys(self) -> frozenset[str]:
        return frozenset(item.key for item in self.fields if item.secret)

    def as_json(self, *, can_test: bool) -> dict[str, Any]:
        """The manifest as the manifest route answers it."""

        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "kind": self.kind,
            "fields": [item.as_json() for item in self.fields],
            "capabilities": sorted(self.capabilities),
            "can_test": can_test,
            "extra_config": self.extra_config,
            "stale_after_seconds": self.stale_after_seconds,
            "extensions": dict(self.extensions),
        }


__all__ = [
    "DEFAULT_STALE_AFTER_SECONDS",
    "ConfigField",
    "FieldOption",
    "FieldType",
    "FieldValue",
    "ProviderManifest",
]
