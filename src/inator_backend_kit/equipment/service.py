"""Equipment commands and queries over an application's repository.

:class:`EquipmentService` is what the routes call; an application may call
it too (a CLI, a background job). Every answer it builds is JSON-ready and
has passed through :func:`scrub_secrets` with the equipment's stored
secrets: no secret value leaves it, whoever put one in a message.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from .config import merge_submitted_config, scrub_secrets, split_config
from .errors import (
    EquipmentConfigError,
    EquipmentNotFound,
    ProviderUnavailable,
    SecretChangeForbidden,
    TestUnsupported,
)
from .manifest import DEFAULT_STALE_AFTER_SECONDS
from .providers import ConnectionTestResult, EquipmentProvider, ProviderRegistry, can_test
from .state import UNKNOWN_STATE, EquipmentState, EquipmentStateSource, Health

LOGGER = logging.getLogger("inator_backend_kit.equipment")

DEFAULT_TEST_TIMEOUT_SECONDS = 15.0
_REFUSED = "The provider refused these settings"


@dataclass(frozen=True, slots=True)
class EquipmentContent:
    """What a create or an update stores: settings and secrets apart."""

    provider_id: str
    name: str
    notes: str | None
    config: Mapping[str, Any]
    secrets: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class EquipmentRecord:
    """One stored piece of equipment, as the repository reads it."""

    id: UUID
    provider_id: str
    name: str
    notes: str | None = None
    config: Mapping[str, Any] = field(default_factory=dict)
    secrets: Mapping[str, str] = field(default_factory=dict)
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @property
    def full_config(self) -> dict[str, Any]:
        """Settings and secrets together, as a provider reads them."""

        return {**self.config, **self.secrets}


@runtime_checkable
class EquipmentRepository(Protocol):
    """The application's equipment table, scoped to the caller.

    Scoping (a workspace, a user) is the repository's: the kit never sees
    another scope's rows because the repository never answers them. A
    write is durable when it returns. A read must not leave a transaction
    open: the routes reach devices after reading.
    """

    async def list_equipment(self) -> Sequence[EquipmentRecord]: ...

    async def get_equipment(self, equipment_id: UUID) -> EquipmentRecord | None: ...

    async def add_equipment(self, content: EquipmentContent) -> EquipmentRecord: ...

    async def replace_equipment(
        self, equipment_id: UUID, content: EquipmentContent
    ) -> EquipmentRecord | None:
        """The stored record; None when there is no such equipment."""
        ...

    async def delete_equipment(self, equipment_id: UUID) -> bool:
        """False when there was no such equipment."""
        ...


class ChangeKind(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    DELETED = "deleted"


@dataclass(frozen=True, slots=True)
class EquipmentChange:
    """A stored change, for the application's device runtime.

    ``record`` (with its secrets: the runtime needs them) is None for a
    deletion.
    """

    kind: ChangeKind
    equipment_id: UUID
    record: EquipmentRecord | None


OnEquipmentChange = Callable[[EquipmentChange], Awaitable[None]]


def _not_blank(value: object) -> bool:
    return not (value is None or (isinstance(value, str) and not value.strip()))


class EquipmentService:
    """Equipment operations for one caller's repository."""

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        repository: EquipmentRepository,
        state: EquipmentStateSource,
        on_change: OnEquipmentChange | None = None,
        test_timeout_seconds: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    ) -> None:
        self.registry = registry
        self.repository = repository
        self.state = state
        self.on_change = on_change
        self.test_timeout_seconds = test_timeout_seconds

    # Queries

    def manifests(self) -> list[dict[str, Any]]:
        return [
            provider.manifest.as_json(can_test=can_test(provider))
            for provider in self.registry.all()
        ]

    async def record(self, equipment_id: UUID) -> EquipmentRecord:
        record = await self.repository.get_equipment(equipment_id)
        if record is None:
            raise EquipmentNotFound()
        return record

    async def list(self) -> list[dict[str, Any]]:
        records = await self.repository.list_equipment()
        return [await self.view(record) for record in records]

    async def get(self, equipment_id: UUID) -> dict[str, Any]:
        return await self.view(await self.record(equipment_id))

    async def view(self, record: EquipmentRecord) -> dict[str, Any]:
        """The record as clients see it: no secret, only which are stored."""

        provider = self.registry.find(record.provider_id)
        manifest = provider.manifest if provider is not None else None
        secrets = record.secrets.values()
        return {
            "id": record.id,
            "provider_id": record.provider_id,
            "provider_label": manifest.label if manifest else None,
            "provider_available": provider is not None,
            "kind": manifest.kind if manifest else None,
            "name": record.name,
            "notes": record.notes,
            "config": scrub_secrets(self._redacted(provider, record), secrets),
            "stored_secrets": sorted(record.secrets),
            "capabilities": sorted(manifest.capabilities) if manifest else [],
            "can_test": provider is not None and can_test(provider),
            "state": scrub_secrets(await self.state_json(record, provider), secrets),
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }

    def _redacted(
        self, provider: EquipmentProvider | None, record: EquipmentRecord
    ) -> dict[str, Any]:
        config = {key: value for key, value in record.config.items() if key not in record.secrets}
        if provider is None:
            return config
        config = {
            key: value
            for key, value in config.items()
            if key not in provider.manifest.secret_keys
        }
        redact = getattr(provider, "redact_config", None)
        if not callable(redact):
            return config
        try:
            redacted = redact(MappingProxyType(config))
            if not isinstance(redacted, Mapping):
                raise TypeError("redact_config must return a mapping")
            return dict(redacted)
        except Exception as error:
            # Fail closed: a provider that cannot redact shows no settings.
            LOGGER.warning(
                "Equipment provider %s could not redact the settings of %s (%s)",
                record.provider_id,
                record.id,
                type(error).__name__,
            )
            return {}

    async def state_json(
        self, record: EquipmentRecord, provider: EquipmentProvider | None = None
    ) -> dict[str, Any]:
        provider = provider or self.registry.find(record.provider_id)
        if provider is None:
            state = EquipmentState(
                status="unavailable",
                health=Health.ERROR,
                detail="The provider of this equipment is not installed",
            )
            stale_after = None
        else:
            state = await self.state.state(record.id) or UNKNOWN_STATE
            stale_after = provider.manifest.stale_after_seconds
        result = state.as_json()
        age = _age_seconds(state.updated_at)
        result["stale"] = age is not None and stale_after is not None and age > stale_after
        return result

    async def diagnostics(
        self, record: EquipmentRecord, *, after: str | None, limit: int
    ) -> dict[str, Any]:
        """State, freshness and the newest ``limit`` events after ``after``."""

        provider = self.registry.find(record.provider_id)
        manifest = provider.manifest if provider is not None else None
        state = await self.state.state(record.id)
        events = await self.state.events(record.id, after=after, limit=limit)
        age = _age_seconds(state.updated_at if state else None)
        stale_after = (
            manifest.stale_after_seconds if manifest else DEFAULT_STALE_AFTER_SECONDS
        )
        freshness = "never" if age is None else ("stale" if age > stale_after else "live")
        result = {
            "equipment_id": record.id,
            "name": record.name,
            "provider_id": record.provider_id,
            "provider_label": manifest.label if manifest else None,
            "state": await self.state_json(record, provider),
            "freshness": {
                "state": freshness,
                "last_update_at": state.updated_at if state else None,
                "age_seconds": age,
                "stale_after_seconds": stale_after,
            },
            "events": [event.as_json() for event in events],
            "latest_event_id": events[0].id if events else after,
        }
        return scrub_secrets(result, record.secrets.values())

    # Commands

    async def create(
        self,
        *,
        provider_id: str,
        name: str,
        notes: str | None,
        config: Mapping[str, Any],
        may_change_secrets: bool = True,
    ) -> dict[str, Any]:
        provider = self.registry.get(provider_id)
        if not may_change_secrets and any(
            _not_blank(config.get(key)) for key in provider.manifest.secret_keys
        ):
            raise SecretChangeForbidden()
        public, secrets = self.prepare(provider, config, previous=None)
        record = await self.repository.add_equipment(
            EquipmentContent(provider_id, name, notes, public, secrets)
        )
        LOGGER.info("Equipment %s added (provider %s)", record.id, provider_id)
        await self._notify(EquipmentChange(ChangeKind.CREATED, record.id, record))
        return await self.view(record)

    async def update(
        self,
        equipment_id: UUID,
        *,
        name: str,
        notes: str | None,
        config: Mapping[str, Any],
        clear_secrets: Collection[str] = (),
        may_change_secrets: bool = True,
    ) -> dict[str, Any]:
        record = await self.record(equipment_id)
        provider = self.registry.find(record.provider_id)
        if provider is None:
            raise ProviderUnavailable(record.provider_id)
        public, secrets = self.prepare(
            provider, config, previous=record, clear_secrets=clear_secrets
        )
        if not may_change_secrets:
            self._refuse_secret_change(provider, config, clear_secrets, record, public)
        stored = await self.repository.replace_equipment(
            equipment_id,
            EquipmentContent(record.provider_id, name, notes, public, secrets),
        )
        if stored is None:
            raise EquipmentNotFound()
        LOGGER.info("Equipment %s updated (provider %s)", stored.id, stored.provider_id)
        await self._notify(EquipmentChange(ChangeKind.UPDATED, stored.id, stored))
        return await self.view(stored)

    @staticmethod
    def _refuse_secret_change(
        provider: EquipmentProvider,
        config: Mapping[str, Any],
        clear_secrets: Collection[str],
        record: EquipmentRecord,
        public: Mapping[str, Any],
    ) -> None:
        # A stored secret belongs to the settings it was stored with: whoever
        # may not change it may not point it at another device either.
        if clear_secrets or any(
            _not_blank(config.get(key)) for key in provider.manifest.secret_keys
        ):
            raise SecretChangeForbidden()
        if record.secrets and dict(public) != dict(record.config):
            raise SecretChangeForbidden()

    async def delete(self, equipment_id: UUID) -> None:
        if not await self.repository.delete_equipment(equipment_id):
            raise EquipmentNotFound()
        LOGGER.info("Equipment %s deleted", equipment_id)
        await self.state.forget(equipment_id)
        await self._notify(EquipmentChange(ChangeKind.DELETED, equipment_id, None))

    async def test(self, equipment_id: UUID) -> dict[str, Any]:
        """Test stored equipment; the result is published to the state source."""

        record = await self.record(equipment_id)
        provider = self.registry.find(record.provider_id)
        if provider is None:
            raise ProviderUnavailable(record.provider_id)
        if not can_test(provider):
            raise TestUnsupported(record.provider_id)
        result = await self._run_test(provider, record.full_config, record.secrets.values())
        await self.state.record_test(record.id, result)
        return _test_json(result)

    async def test_draft(
        self,
        *,
        provider_id: str,
        config: Mapping[str, Any],
        equipment_id: UUID | None = None,
        clear_secrets: Collection[str] = (),
        may_change_secrets: bool = True,
    ) -> dict[str, Any]:
        """Test settings before they are saved.

        With ``equipment_id`` a secret left blank is the stored one, so an
        edit form can test without typing it again; the settings it is used
        with must then be the stored ones unless the caller may change
        secrets.
        """

        provider = self.registry.get(provider_id)
        if not can_test(provider):
            raise TestUnsupported(provider_id)
        previous = None
        if equipment_id is not None:
            previous = await self.record(equipment_id)
            if previous.provider_id != provider_id:
                previous = None
        public, secrets = self.prepare(
            provider, config, previous=previous, clear_secrets=clear_secrets
        )
        if not may_change_secrets and previous is not None and previous.secrets:
            reused = any(previous.secrets.get(key) == value for key, value in secrets.items())
            if reused and dict(public) != dict(previous.config):
                raise SecretChangeForbidden()
        known = [*secrets.values(), *(previous.secrets.values() if previous else ())]
        result = await self._run_test(provider, {**public, **secrets}, known)
        return _test_json(result)

    def prepare(
        self,
        provider: EquipmentProvider,
        submitted: Mapping[str, Any],
        *,
        previous: EquipmentRecord | None,
        clear_secrets: Collection[str] = (),
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """``(settings, secrets)`` to store for ``submitted``.

        The kit's field checks, then the provider's ``validate_config``; a
        message either writes passes through :func:`scrub_secrets`.
        """

        manifest = provider.manifest
        stored = dict(previous.secrets) if previous else {}
        merged = merge_submitted_config(
            manifest, submitted, stored_secrets=stored, clear_secrets=clear_secrets
        )
        validate = getattr(provider, "validate_config", None)
        if callable(validate):
            known = [
                *(value for key, value in merged.items() if key in manifest.secret_keys),
                *stored.values(),
            ]
            known = [value for value in known if isinstance(value, str)]
            try:
                validated = validate(
                    merged, previous=previous.full_config if previous else None
                )
            except EquipmentConfigError as error:
                raise EquipmentConfigError(
                    _message(scrub_secrets(error.message, known)),
                    fields=scrub_secrets(dict(error.fields), known),
                ) from None
            except (ValueError, TypeError) as error:
                raise EquipmentConfigError(
                    _message(scrub_secrets(str(error), known))
                ) from None
            if not isinstance(validated, Mapping):
                raise TypeError(f"validate_config of {manifest.id!r} must return a mapping")
            merged = dict(validated)
        return split_config(manifest, merged)

    async def _run_test(
        self,
        provider: EquipmentProvider,
        config: Mapping[str, Any],
        secrets: Collection[str],
    ) -> ConnectionTestResult:
        provider_id = provider.manifest.id
        try:
            result = await asyncio.wait_for(
                provider.test_connection(MappingProxyType(dict(config))),  # type: ignore[attr-defined]
                timeout=self.test_timeout_seconds,
            )
            if not isinstance(result, ConnectionTestResult):
                raise TypeError("test_connection must return a ConnectionTestResult")
        except TimeoutError:
            result = ConnectionTestResult(
                ok=False,
                message=f"The device did not answer within {self.test_timeout_seconds:g} s",
            )
        except Exception as error:
            # The type only: a provider's message may quote what it was given.
            LOGGER.warning(
                "Equipment provider %s failed a connection test (%s)",
                provider_id,
                type(error).__name__,
            )
            result = ConnectionTestResult(
                ok=False, message=_message(str(error), "The connection test failed")
            )
        return _scrubbed_result(result, secrets)

    async def _notify(self, change: EquipmentChange) -> None:
        if self.on_change is None:
            return
        try:
            await self.on_change(change)
        except Exception as error:
            LOGGER.warning(
                "Equipment change hook failed for %s %s (%s)",
                change.kind.value,
                change.equipment_id,
                type(error).__name__,
            )


def _message(text: str, fallback: str = _REFUSED) -> str:
    text = " ".join(text.split())
    return text or fallback


def _age_seconds(updated_at: datetime | None) -> float | None:
    if updated_at is None:
        return None
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - updated_at).total_seconds())


def _scrubbed_result(
    result: ConnectionTestResult, secrets: Collection[str]
) -> ConnectionTestResult:
    state = result.state
    if state is not None:
        state = replace(
            state,
            status=scrub_secrets(state.status, secrets),
            detail=scrub_secrets(state.detail, secrets),
            metrics=scrub_secrets(dict(state.metrics), secrets),
            facts=scrub_secrets(dict(state.facts), secrets),
        )
    return replace(
        result,
        message=_message(scrub_secrets(result.message, secrets), "No message"),
        details=scrub_secrets(dict(result.details), secrets),
        state=state,
        checked_at=result.checked_at or datetime.now(UTC),
    )


def _test_json(result: ConnectionTestResult) -> dict[str, Any]:
    return {
        "ok": result.ok,
        "message": result.message,
        "details": dict(result.details),
        "state": result.state.as_json() if result.state is not None else None,
        "checked_at": result.checked_at,
    }


__all__ = [
    "DEFAULT_TEST_TIMEOUT_SECONDS",
    "ChangeKind",
    "EquipmentChange",
    "EquipmentContent",
    "EquipmentRecord",
    "EquipmentRepository",
    "EquipmentService",
    "OnEquipmentChange",
]
