"""The provider contract and the registry that finds installed providers.

A provider is any object with a ``manifest``. Three hooks are optional and
found by name:

- ``validate_config(config, *, previous)``: the settings after the kit's
  checks, secrets included (``previous`` is the stored configuration on an
  update, None on a create). Returns the configuration to store; raises
  :class:`EquipmentConfigError` (or ``ValueError``/``TypeError``) to refuse.
- ``redact_config(config)``: the non-secret settings as clients may see
  them. The kit has already removed every ``secret`` field; this is for a
  provider whose ``extra_config`` carries something it must hide.
- ``async test_connection(config)``: reach the device with these settings
  and answer a :class:`ConnectionTestResult`. A hook that also takes the
  keyword ``equipment_id`` is told which stored equipment it tests (None for
  settings not saved yet). Without the hook the test routes
  answer ``equipment.test_unsupported``.

Everything else on the provider (a device runtime, transports, safety
limits) is the application's: the kit never calls it.
"""

from __future__ import annotations

import inspect
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from importlib.metadata import entry_points
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from .errors import ProviderUnknown
from .manifest import ProviderManifest
from .state import EquipmentState


@runtime_checkable
class EquipmentProvider(Protocol):
    manifest: ProviderManifest


@runtime_checkable
class ValidatingProvider(EquipmentProvider, Protocol):
    def validate_config(
        self, config: Mapping[str, Any], *, previous: Mapping[str, Any] | None
    ) -> Mapping[str, Any]: ...


@runtime_checkable
class RedactingProvider(EquipmentProvider, Protocol):
    def redact_config(self, config: Mapping[str, Any]) -> Mapping[str, Any]: ...


@runtime_checkable
class TestingProvider(EquipmentProvider, Protocol):
    async def test_connection(self, config: Mapping[str, Any]) -> ConnectionTestResult: ...


@runtime_checkable
class TargetedTestingProvider(EquipmentProvider, Protocol):
    """A test hook told which stored equipment it tests (None for new settings)."""

    async def test_connection(
        self, config: Mapping[str, Any], *, equipment_id: UUID | None = None
    ) -> ConnectionTestResult: ...


@dataclass(frozen=True, slots=True)
class ConnectionTestResult:
    """What a connection test found.

    ``message`` is shown to the person who asked ("Connected, firmware
    1.4"). ``state`` is the device state the test saw, published to the
    state source when the equipment is stored. ``details`` are extra facts
    shown beside the message.
    """

    __test__ = False  # not a pytest class

    ok: bool
    message: str
    state: EquipmentState | None = None
    details: Mapping[str, str | int | float | bool | None] = field(default_factory=dict)
    checked_at: datetime | None = None


def can_test(provider: EquipmentProvider) -> bool:
    return callable(getattr(provider, "test_connection", None))


def tests_stored_equipment(provider: EquipmentProvider) -> bool:
    """Whether ``test_connection`` takes the keyword ``equipment_id``.

    Such a hook is told which stored equipment it tests (None for new
    settings), so the application can refuse to disturb a device its runtime
    is using. A hook without the keyword is called with the settings alone.
    """
    hook = getattr(provider, "test_connection", None)
    if not callable(hook):
        return False
    try:
        parameters = inspect.signature(hook).parameters.values()
    except (TypeError, ValueError):
        return False
    # Declared by name only: a ``**kwargs`` wrapper never asked for it.
    return any(
        parameter.name == "equipment_id" and parameter.kind is not parameter.POSITIONAL_ONLY
        for parameter in parameters
    )


def _manifest_of(provider: object, *, source: str) -> ProviderManifest:
    manifest = getattr(provider, "manifest", None)
    if not isinstance(manifest, ProviderManifest):
        raise TypeError(f"{source} is not an equipment provider: it has no ProviderManifest")
    return manifest


class ProviderRegistry:
    """The installed providers, by manifest id."""

    def __init__(self, providers: Iterable[EquipmentProvider] = ()) -> None:
        self._providers: dict[str, EquipmentProvider] = {}
        for provider in providers:
            self.register(provider)

    @classmethod
    def from_entry_points(
        cls, group: str, *, providers: Iterable[EquipmentProvider] = ()
    ) -> ProviderRegistry:
        """Every provider installed under the entry-point ``group``.

        An entry point names a provider object, or a class or factory that
        builds one when called without arguments. ``providers`` are
        registered first (the application's built-in ones).
        """

        if not isinstance(group, str) or not group:
            raise ValueError("An entry-point group name is required")
        registry = cls(providers)
        for entry_point in sorted(entry_points(group=group), key=lambda item: item.name):
            loaded = entry_point.load()
            provider = loaded if hasattr(loaded, "manifest") and not isinstance(
                loaded, type
            ) else loaded()
            _manifest_of(provider, source=f"Entry point {entry_point.name!r} of {group!r}")
            registry.register(provider)
        return registry

    def register(self, provider: EquipmentProvider) -> None:
        manifest = _manifest_of(provider, source=repr(provider))
        if manifest.id in self._providers:
            raise ValueError(f"Equipment provider already registered: {manifest.id}")
        self._providers[manifest.id] = provider

    def find(self, provider_id: str) -> EquipmentProvider | None:
        return self._providers.get(provider_id)

    def get(self, provider_id: str) -> EquipmentProvider:
        """The provider, or :class:`ProviderUnknown`."""

        provider = self._providers.get(provider_id)
        if provider is None:
            raise ProviderUnknown(provider_id)
        return provider

    def all(self) -> tuple[EquipmentProvider, ...]:
        return tuple(self._providers.values())


__all__ = [
    "ConnectionTestResult",
    "EquipmentProvider",
    "ProviderRegistry",
    "RedactingProvider",
    "TargetedTestingProvider",
    "TestingProvider",
    "ValidatingProvider",
    "can_test",
    "tests_stored_equipment",
]
