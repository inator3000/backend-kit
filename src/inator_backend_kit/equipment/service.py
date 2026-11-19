"""Equipment commands and queries over an application's unit of work.

:class:`EquipmentService` is what the routes call; an application may call
it too (a CLI, a background job). Every answer it builds is JSON-ready.
Secret settings are left out by key; the other settings and every text a
provider or the runtime wrote have passed through :func:`scrub_secrets`
with the equipment's stored secrets: no secret value leaves it, whoever put
one in a setting or a message. A setting sent back as it was answered keeps
its stored value.

Each command owns one transaction (``EquipmentUnitOfWork``): it reads what
it changes under a row lock, writes, builds its answer, then commits. A
query reads in a unit of work it leaves without committing, so no
transaction stays open while a device is reached.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from ..uow import UnitOfWork
from .config import (
    merge_submitted_config,
    scrub_secrets,
    secret_left_unchanged,
    split_config,
)
from .errors import (
    EquipmentConfigError,
    EquipmentNotFound,
    ProviderUnavailable,
    SecretChangeForbidden,
    TestUnsupported,
)
from .manifest import DEFAULT_STALE_AFTER_SECONDS
from .providers import (
    ConnectionTestResult,
    EquipmentProvider,
    ProviderRegistry,
    can_test,
    tests_stored_equipment,
)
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
    another scope's rows because the repository never answers them. It
    never commits or rolls back: the unit of work it belongs to does. A
    write is flushed when it returns, with server-set columns read back.
    """

    async def list_equipment(self) -> Sequence[EquipmentRecord]: ...

    async def get_equipment(
        self, equipment_id: UUID, *, for_update: bool = False
    ) -> EquipmentRecord | None:
        """``for_update``: lock the row until the unit of work ends, so the
        update computed from this read is the one written."""
        ...

    async def add_equipment(self, content: EquipmentContent) -> EquipmentRecord: ...

    async def replace_equipment(
        self, equipment_id: UUID, content: EquipmentContent
    ) -> EquipmentRecord | None:
        """The stored record; None when there is no such equipment."""
        ...

    async def delete_equipment(self, equipment_id: UUID) -> bool:
        """False when there was no such equipment."""
        ...


@runtime_checkable
class EquipmentUnitOfWork(UnitOfWork, Protocol):
    """One transaction over the caller's equipment table."""

    equipment: EquipmentRepository


EquipmentUnitOfWorkFactory = Callable[[], EquipmentUnitOfWork]
"""A fresh :class:`EquipmentUnitOfWork` per call: one per command or query."""


@dataclass(frozen=True, slots=True)
class StatusSnapshot:
    """One ``status`` frame.

    ``records`` is what the next snapshot reads states for; ``complete`` is
    false when equipment appeared whose state this one did not read yet.
    """

    items: list[dict[str, Any]]
    records: tuple[EquipmentRecord, ...]
    complete: bool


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


def _sets_secret(value: object) -> bool:
    return not secret_left_unchanged(value)


class EquipmentService:
    """Equipment operations for one caller's repository."""

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        unit_of_work: EquipmentUnitOfWorkFactory,
        state: EquipmentStateSource,
        on_change: OnEquipmentChange | None = None,
        test_timeout_seconds: float = DEFAULT_TEST_TIMEOUT_SECONDS,
    ) -> None:
        self.registry = registry
        self.unit_of_work = unit_of_work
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
        # Left without a commit: the read transaction ends here.
        async with self.unit_of_work() as uow:
            record = await uow.equipment.get_equipment(equipment_id)
        if record is None:
            raise EquipmentNotFound()
        return record

    async def records(self) -> list[EquipmentRecord]:
        async with self.unit_of_work() as uow:
            return list(await uow.equipment.list_equipment())

    async def list(self) -> list[dict[str, Any]]:
        return [await self.view(record) for record in await self.records()]

    async def get(self, equipment_id: UUID) -> dict[str, Any]:
        return await self.view(await self.record(equipment_id))

    async def view(self, record: EquipmentRecord) -> dict[str, Any]:
        """The record as clients see it: no secret, only which are stored."""

        provider = self.registry.find(record.provider_id)
        manifest = provider.manifest if provider is not None else None
        secrets = await self.masked(record)
        return {
            "id": record.id,
            "provider_id": record.provider_id,
            "provider_label": manifest.label if manifest else None,
            "provider_available": provider is not None,
            "kind": manifest.kind if manifest else None,
            "name": record.name,
            "notes": record.notes,
            # Secret settings are taken out by key; a secret quoted in another
            # one (a camera URL with its password) is masked, in the values:
            # the keys are the manifest's. A form saving this back gets the
            # stored value (``_unmasked``).
            "config": {
                key: scrub_secrets(value, secrets)
                for key, value in self._redacted(provider, record).items()
            },
            "stored_secrets": sorted(record.secrets),
            "capabilities": sorted(manifest.capabilities) if manifest else [],
            "can_test": provider is not None and can_test(provider),
            "state": _scrubbed_state(await self.state_json(record, provider), secrets),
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

    async def _unmasked(
        self, record: EquipmentRecord, submitted: Mapping[str, Any]
    ) -> dict[str, Any]:
        """``submitted`` with each setting sent back exactly as an answer
        showed it (a secret in it masked) put back to its stored value.

        An edit form is filled from the answer and a PUT replaces the
        settings: without this, saving a form unchanged would store the mask
        in place of the user name that equals the password.
        """

        secrets = await self.masked(record)
        result = dict(submitted)
        for key, stored in record.config.items():
            if key in record.secrets or key not in result:
                continue
            shown = scrub_secrets(stored, secrets)
            if shown != stored and result[key] == shown:
                result[key] = stored
        return result

    async def masked(self, record: EquipmentRecord) -> list[str]:
        """What every answer about ``record`` masks, in one pass: its secrets
        as read now and those an update replaced (the state source keeps
        them: the runtime may quote one late)."""

        return [*record.secrets.values(), *await self.state.retired_secrets(record.id)]

    async def state_json(
        self, record: EquipmentRecord, provider: EquipmentProvider | None = None
    ) -> dict[str, Any]:
        """The record's live state, unscrubbed."""

        return self._state_json(record, provider, await self.state.state(record.id))

    def _state_json(
        self,
        record: EquipmentRecord,
        provider: EquipmentProvider | None,
        current: EquipmentState | None,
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
            state = current or UNKNOWN_STATE
            stale_after = provider.manifest.stale_after_seconds
        result = state.as_json()
        age = _age_seconds(state.updated_at)
        result["stale"] = age is not None and stale_after is not None and age > stale_after
        return result

    # A stream frame quotes what the runtime published; the runtime may hold
    # a secret newer than the one a stream read before. So a frame's state is
    # read first and the secrets that scrub it after it, and a stream passes
    # ``seen``: every secret it has read stays masked (an old key too).

    async def diagnostics(
        self,
        equipment_id: UUID,
        *,
        after: str | None,
        limit: int,
        seen: set[str] | None = None,
    ) -> dict[str, Any]:
        """State, freshness and the newest ``limit`` events after ``after``.

        ``seen``: a set the caller keeps across calls (a stream); the
        secrets read are added to it and all of it is masked.
        """

        state = await self.state.state(equipment_id)
        events = await self.state.events(equipment_id, after=after, limit=limit)
        record = await self.record(equipment_id)
        provider = self.registry.find(record.provider_id)
        manifest = provider.manifest if provider is not None else None
        secrets = _remember(seen, await self.masked(record))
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
            "state": _scrubbed_state(self._state_json(record, provider, state), secrets),
            "freshness": {
                "state": freshness,
                "last_update_at": state.updated_at if state else None,
                "age_seconds": age,
                "stale_after_seconds": stale_after,
            },
            "events": [_scrubbed_event(event.as_json(), secrets) for event in events],
            "latest_event_id": events[0].id if events else after,
        }
        return result

    async def status_snapshot(
        self,
        previous: Sequence[EquipmentRecord] | None = None,
        *,
        seen: set[str] | None = None,
    ) -> StatusSnapshot:
        """Every device's state: ``{"id", "state"}`` items.

        ``previous`` is the last snapshot's ``records`` (one scoped read per
        snapshot then); without it the equipment is read first as well.
        """

        if previous is None:
            previous = await self.records()
        states = {record.id: await self.state.state(record.id) for record in previous}
        records = await self.records()
        secrets = _remember(seen, [value for record in records for value in await self.masked(record)])
        items = [
            {
                "id": str(record.id),
                "state": _scrubbed_state(
                    self._state_json(record, None, states[record.id]), secrets
                ),
            }
            for record in records
            if record.id in states
        ]
        return StatusSnapshot(
            items, tuple(records), all(record.id in states for record in records)
        )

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
            _sets_secret(config.get(key)) for key in provider.manifest.secret_keys
        ):
            raise SecretChangeForbidden()
        public, secrets = self.prepare(provider, config, previous=None)
        async with self.unit_of_work() as uow:
            record = await uow.equipment.add_equipment(
                EquipmentContent(provider_id, name, notes, public, secrets)
            )
            answer = await self.view(record)
            await uow.commit()
        LOGGER.info("Equipment %s added (provider %s)", record.id, provider_id)
        await self._notify(EquipmentChange(ChangeKind.CREATED, record.id, record))
        return answer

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
        async with self.unit_of_work() as uow:
            # Locked until the commit: a concurrent update (a key rotation)
            # either lands before this read or waits for this write, never
            # under it.
            record = await uow.equipment.get_equipment(equipment_id, for_update=True)
            if record is None:
                raise EquipmentNotFound()
            provider = self.registry.find(record.provider_id)
            if provider is None:
                raise ProviderUnavailable(record.provider_id)
            config = await self._unmasked(record, config)
            public, secrets = self.prepare(
                provider, config, previous=record, clear_secrets=clear_secrets
            )
            if not may_change_secrets:
                self._refuse_secret_change(provider, config, clear_secrets, record, public)
            # A secret this update replaces is masked only while the state
            # source remembers it (``masked``): from before the commit, so no
            # answer (this one, a concurrent read, whatever the runtime
            # quotes while switching or later) has a moment without it. If
            # the commit fails, the key is still stored and masked anyway.
            retired = set(record.secrets.values()) - set(secrets.values())
            if retired:
                await self._retire(equipment_id, retired)
            stored = await uow.equipment.replace_equipment(
                equipment_id,
                EquipmentContent(record.provider_id, name, notes, public, secrets),
            )
            if stored is None:
                raise EquipmentNotFound()
            answer = await self.view(stored)
            await uow.commit()
        LOGGER.info("Equipment %s updated (provider %s)", stored.id, stored.provider_id)
        await self._notify(EquipmentChange(ChangeKind.UPDATED, stored.id, stored))
        return answer

    async def _retire(self, equipment_id: UUID, secrets: Collection[str]) -> None:
        try:
            await self.state.retire_secrets(equipment_id, secrets)
        except Exception as error:
            # Fail closed: what cannot be cleaned is dropped.
            LOGGER.warning(
                "Equipment state source could not retire the replaced secrets of %s (%s);"
                " forgetting its state",
                equipment_id,
                type(error).__name__,
            )
            await self.state.forget(equipment_id)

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
            _sets_secret(config.get(key)) for key in provider.manifest.secret_keys
        ):
            raise SecretChangeForbidden()
        if record.secrets and dict(public) != dict(record.config):
            raise SecretChangeForbidden()

    async def delete(self, equipment_id: UUID) -> None:
        async with self.unit_of_work() as uow:
            if not await uow.equipment.delete_equipment(equipment_id):
                raise EquipmentNotFound()
            await uow.commit()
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
        result = await self._run_test(
            provider, record.full_config, await self.masked(record), record.id
        )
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
            else:
                config = await self._unmasked(previous, config)
        public, secrets = self.prepare(
            provider, config, previous=previous, clear_secrets=clear_secrets
        )
        if not may_change_secrets and previous is not None and previous.secrets:
            reused = any(previous.secrets.get(key) == value for key, value in secrets.items())
            if reused and dict(public) != dict(previous.config):
                raise SecretChangeForbidden()
        known = [*secrets.values(), *(await self.masked(previous) if previous else ())]
        result = await self._run_test(
            provider,
            {**public, **secrets},
            known,
            previous.id if previous is not None else None,
        )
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
                    # Keyed by the manifest's fields: only the messages.
                    fields={
                        key: scrub_secrets(text, known) for key, text in error.fields.items()
                    },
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
        equipment_id: UUID | None = None,
    ) -> ConnectionTestResult:
        provider_id = provider.manifest.id
        target = {"equipment_id": equipment_id} if tests_stored_equipment(provider) else {}
        try:
            result = await asyncio.wait_for(
                provider.test_connection(MappingProxyType(dict(config)), **target),  # type: ignore[attr-defined]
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


def _remember(seen: set[str] | None, secrets: Iterable[str]) -> Collection[str]:
    if seen is None:
        return list(secrets)
    seen.update(value for value in secrets if value)
    return seen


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


# What a provider or the runtime wrote, field by field. Keys, ids, times,
# enum literals and the user's own name are the answer's structure: masking a
# secret that happens to spell one ("unknown", "event", an event's sequence
# number) would break the answer, not hide anything.
_STATE_TEXT = ("status", "detail", "metrics", "facts")
_EVENT_TEXT = ("kind", "summary", "data", "raw_hex")


def _scrubbed_state(state: dict[str, Any], secrets: Collection[str]) -> dict[str, Any]:
    return {**state, **{key: scrub_secrets(state[key], secrets) for key in _STATE_TEXT}}


def _scrubbed_event(event: dict[str, Any], secrets: Collection[str]) -> dict[str, Any]:
    return {**event, **{key: scrub_secrets(event[key], secrets) for key in _EVENT_TEXT}}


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
    "EquipmentUnitOfWork",
    "EquipmentUnitOfWorkFactory",
    "OnEquipmentChange",
    "StatusSnapshot",
]
