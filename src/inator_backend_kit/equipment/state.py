"""Live equipment state and diagnostic events.

The routes read state through an :class:`EquipmentStateSource`. The kit's
:class:`EquipmentStateHub` is one kept in memory: the application's device
runtime publishes what it sees (``publish``, ``record_event``) and every
open status or diagnostics stream wakes up. An application that keeps its
evidence in the database implements the protocol itself.

Nothing here knows about secrets: the routes mask every stored secret in
what a source answers before it leaves the server.
"""

from __future__ import annotations

import asyncio
import math
import secrets as _random
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from uuid import UUID

from .config import scrub_secrets

if TYPE_CHECKING:
    from .providers import ConnectionTestResult

MetricValue = str | int | float | bool | None
DEFAULT_MAX_EVENTS = 200


class Health(StrEnum):
    """How a client colours a state: ok, warning, error or unknown."""

    OK = "ok"
    WARNING = "warning"
    ERROR = "error"
    UNKNOWN = "unknown"


class EventLevel(StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class EventDirection(StrEnum):
    """``in`` from the device, ``out`` to it, ``internal`` a runtime decision."""

    IN = "in"
    OUT = "out"
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class EquipmentState:
    """What the runtime last knew about one device.

    ``status`` is the word a client shows ("online", "brewing", "offline");
    ``health`` how it colours it. ``detail`` is one line beside it (the
    latest error, "Water tank empty"). ``metrics`` are parsed values and
    ``facts`` labelled facts ("Firmware": "1.4") for the diagnostics view.
    """

    status: str = "unknown"
    health: Health = Health.UNKNOWN
    detail: str | None = None
    metrics: Mapping[str, MetricValue] = field(default_factory=dict)
    facts: Mapping[str, str] = field(default_factory=dict)
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "health", Health(self.health))
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))
        object.__setattr__(self, "facts", MappingProxyType(dict(self.facts)))

    def as_json(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "health": self.health.value,
            "detail": self.detail,
            "metrics": {
                key: (None if isinstance(value, float) and not math.isfinite(value) else value)
                for key, value in self.metrics.items()
            },
            "facts": dict(self.facts),
            "updated_at": self.updated_at,
        }


UNKNOWN_STATE = EquipmentState()


@dataclass(frozen=True, slots=True)
class DiagnosticEvent:
    """One entry of a device's diagnostic feed.

    ``id`` orders the feed: a client resumes after the last one it has.
    ``data`` is the parsed content, ``raw_hex`` the bytes on the wire.
    """

    id: str
    at: datetime
    kind: str
    summary: str
    level: EventLevel = EventLevel.INFO
    direction: EventDirection = EventDirection.INTERNAL
    data: Mapping[str, Any] | None = None
    raw_hex: str | None = None

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "kind": self.kind,
            "summary": self.summary,
            "level": EventLevel(self.level).value,
            "direction": EventDirection(self.direction).value,
            "data": dict(self.data) if self.data is not None else None,
            "raw_hex": self.raw_hex,
        }


@runtime_checkable
class EquipmentStateSource(Protocol):
    """Where the routes read live state and diagnostic events."""

    async def state(self, equipment_id: UUID) -> EquipmentState | None: ...

    async def events(
        self, equipment_id: UUID, *, after: str | None, limit: int
    ) -> Sequence[DiagnosticEvent]:
        """The newest ``limit`` events after ``after``, newest first.

        An ``after`` the source does not know (from before a restart) is
        ignored.
        """
        ...

    async def wait_for_change(self, equipment_id: UUID | None, *, timeout: float) -> None:
        """Return when the device's state or feed changes (any device for
        None), or after ``timeout`` seconds."""
        ...

    async def record_test(self, equipment_id: UUID, result: ConnectionTestResult) -> None:
        """A connection test of stored equipment finished."""
        ...

    async def forget(self, equipment_id: UUID) -> None:
        """The equipment was deleted."""
        ...

    async def retire_secrets(
        self, equipment_id: UUID, secrets: Collection[str], *, current: Collection[str]
    ) -> None:
        """An update replaced or removed these secret values: the state and
        events kept for the device must not quote them any more, nor what
        the runtime publishes for it later (mask them or drop what does).
        The routes only mask the secrets stored now, ``current``: mask both
        in one :func:`scrub_secrets` call, or a new key that contains the
        old one would be masked only in part."""
        ...


class EquipmentStateHub:
    """An in-memory :class:`EquipmentStateSource` the runtime publishes to.

    One per process; it keeps each device's last state and its newest
    ``max_events`` events. Event ids carry the hub's start, so an id from
    before a restart is never mistaken for a newer one.
    """

    def __init__(self, *, max_events: int = DEFAULT_MAX_EVENTS) -> None:
        if isinstance(max_events, bool) or not isinstance(max_events, int) or max_events < 1:
            raise ValueError("max_events must be a positive whole number")
        self._max_events = max_events
        self._epoch = _random.token_hex(4)
        self._sequence = 0
        self._states: dict[UUID, EquipmentState] = {}
        self._events: dict[UUID, deque[tuple[int, DiagnosticEvent]]] = {}
        self._versions: dict[UUID, int] = {}
        # Per device until it is deleted, the secret values an update
        # replaced (the runtime may still quote one late: a call that started
        # on it) together with the current ones, masked in one pass.
        self._retired: dict[UUID, set[str]] = {}
        self._masks: dict[UUID, frozenset[str]] = {}
        self._version = 0
        self._signal = asyncio.Event()

    def _changed(self, equipment_id: UUID) -> None:
        self._version += 1
        self._versions[equipment_id] = self._version
        signal, self._signal = self._signal, asyncio.Event()
        signal.set()

    def publish(self, equipment_id: UUID, state: EquipmentState) -> EquipmentState:
        """Store the device's state; ``updated_at`` defaults to now."""

        if state.updated_at is None:
            state = replace(state, updated_at=datetime.now(UTC))
        state = _scrubbed_state(state, self._masks.get(equipment_id, ()))
        self._states[equipment_id] = state
        self._changed(equipment_id)
        return state

    def record_event(
        self,
        equipment_id: UUID,
        *,
        kind: str,
        summary: str,
        level: EventLevel = EventLevel.INFO,
        direction: EventDirection = EventDirection.INTERNAL,
        data: Mapping[str, Any] | None = None,
        raw_hex: str | None = None,
        at: datetime | None = None,
    ) -> DiagnosticEvent:
        self._sequence += 1
        event = DiagnosticEvent(
            id=f"{self._epoch}-{self._sequence}",
            at=at or datetime.now(UTC),
            kind=kind,
            summary=summary,
            level=EventLevel(level),
            direction=EventDirection(direction),
            data=dict(data) if data is not None else None,
            raw_hex=raw_hex,
        )
        event = _scrubbed_event(event, self._masks.get(equipment_id, ()))
        feed = self._events.setdefault(equipment_id, deque(maxlen=self._max_events))
        feed.append((self._sequence, event))
        self._changed(equipment_id)
        return event

    def current(self, equipment_id: UUID) -> EquipmentState | None:
        return self._states.get(equipment_id)

    async def state(self, equipment_id: UUID) -> EquipmentState | None:
        return self._states.get(equipment_id)

    def _sequence_of(self, event_id: str | None) -> int:
        if not event_id:
            return 0
        epoch, _, sequence = event_id.partition("-")
        if epoch != self._epoch or not sequence.isdigit():
            return 0
        return int(sequence)

    async def events(
        self, equipment_id: UUID, *, after: str | None, limit: int
    ) -> Sequence[DiagnosticEvent]:
        floor = self._sequence_of(after)
        newest = [
            event for sequence, event in reversed(self._events.get(equipment_id, ()))
            if sequence > floor
        ]
        return newest[: max(limit, 0)]

    async def wait_for_change(self, equipment_id: UUID | None, *, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        start = self._version if equipment_id is None else self._versions.get(equipment_id, 0)
        while True:
            now = self._version if equipment_id is None else self._versions.get(equipment_id, 0)
            remaining = deadline - loop.time()
            if now != start or remaining <= 0:
                return
            try:
                await asyncio.wait_for(self._signal.wait(), remaining)
            except TimeoutError:
                return

    async def record_test(self, equipment_id: UUID, result: ConnectionTestResult) -> None:
        if result.state is not None:
            self.publish(equipment_id, result.state)
        self.record_event(
            equipment_id,
            kind="connection_test",
            summary=result.message,
            level=EventLevel.INFO if result.ok else EventLevel.ERROR,
            data=dict(result.details) or None,
        )

    async def forget(self, equipment_id: UUID) -> None:
        self._states.pop(equipment_id, None)
        self._events.pop(equipment_id, None)
        self._retired.pop(equipment_id, None)
        self._masks.pop(equipment_id, None)
        self._changed(equipment_id)

    async def retire_secrets(
        self, equipment_id: UUID, secrets: Collection[str], *, current: Collection[str]
    ) -> None:
        """Mask ``secrets`` in what is kept, and in whatever is published for
        the device from now until it is deleted, in one pass with ``current``."""

        values = {value for value in secrets if value}
        if not values:
            return
        retired = self._retired.setdefault(equipment_id, set())
        retired |= values
        masks = frozenset(retired | {value for value in current if value})
        self._masks[equipment_id] = masks
        state = self._states.get(equipment_id)
        if state is not None:
            self._states[equipment_id] = _scrubbed_state(state, masks)
        feed = self._events.get(equipment_id)
        if feed:
            for index, (sequence, event) in enumerate(feed):
                feed[index] = (sequence, _scrubbed_event(event, masks))


def _scrubbed_state(state: EquipmentState, secrets: Collection[str]) -> EquipmentState:
    if not secrets:
        return state
    return replace(
        state,
        status=scrub_secrets(state.status, secrets),
        detail=scrub_secrets(state.detail, secrets),
        metrics=scrub_secrets(dict(state.metrics), secrets),
        facts=scrub_secrets(dict(state.facts), secrets),
    )


def _scrubbed_event(event: DiagnosticEvent, secrets: Collection[str]) -> DiagnosticEvent:
    if not secrets:
        return event
    return replace(
        event,
        kind=scrub_secrets(event.kind, secrets),
        summary=scrub_secrets(event.summary, secrets),
        data=scrub_secrets(dict(event.data), secrets) if event.data is not None else None,
        raw_hex=scrub_secrets(event.raw_hex, secrets),
    )


__all__ = [
    "DEFAULT_MAX_EVENTS",
    "UNKNOWN_STATE",
    "DiagnosticEvent",
    "EquipmentState",
    "EquipmentStateHub",
    "EquipmentStateSource",
    "EventDirection",
    "EventLevel",
    "Health",
    "MetricValue",
]
