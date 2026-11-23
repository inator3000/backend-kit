"""What an application tells its users about: the event types it declares,
the channels a notification can take, and each event's default per channel.

An event's key is stored with every notification and preference, so it is
part of the application's data: rename one with a migration, never in code
alone.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from enum import StrEnum

MAX_EVENT_KEY_LENGTH = 64
_EVENT_KEY = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


class Channel(StrEnum):
    """Where a notification goes.

    ``inbox`` is the in-app list behind the bell; every other channel is
    delivered by the outbox worker: ``push`` to the user's browsers (Web
    Push), ``ntfy`` to the user's topic on the operator's ntfy server.
    """

    INBOX = "inbox"
    PUSH = "push"
    NTFY = "ntfy"


DELIVERED_CHANNELS: tuple[Channel, ...] = (Channel.PUSH, Channel.NTFY)
"""Channels the outbox worker delivers (everything but the inbox)."""

CHANNEL_LABELS: dict[Channel, str] = {
    Channel.INBOX: "In app",
    Channel.PUSH: "Push",
    Channel.NTFY: "ntfy",
}


@dataclass(frozen=True)
class NotificationEvent:
    """One kind of notification: ``maintenance.due``.

    ``defaults`` is what a user gets before they change anything; a channel
    left out is off.
    """

    key: str
    label: str
    description: str = ""
    defaults: Mapping[Channel, bool] = field(default_factory=lambda: {Channel.INBOX: True})

    def __post_init__(self) -> None:
        if len(self.key) > MAX_EVENT_KEY_LENGTH or not _EVENT_KEY.fullmatch(self.key):
            raise ValueError(
                "an event key is dotted lower-case words, such as maintenance.due, "
                f"at most {MAX_EVENT_KEY_LENGTH} characters"
            )
        if not self.label.strip():
            raise ValueError("an event needs a label")

    def default(self, channel: Channel) -> bool:
        return bool(self.defaults.get(channel, False))


class EventRegistry:
    """An application's event types, in the order its settings list them."""

    def __init__(self, events: Iterable[NotificationEvent]) -> None:
        self._events: dict[str, NotificationEvent] = {}
        for event in events:
            if event.key in self._events:
                raise ValueError(f"the event {event.key} is declared twice")
            self._events[event.key] = event

    def __iter__(self) -> Iterator[NotificationEvent]:
        return iter(self._events.values())

    def __contains__(self, key: object) -> bool:
        return key in self._events

    def __getitem__(self, key: str) -> NotificationEvent:
        try:
            return self._events[key]
        except KeyError:
            raise KeyError(f"no notification event {key!r} is declared") from None


__all__ = [
    "CHANNEL_LABELS",
    "DELIVERED_CHANNELS",
    "MAX_EVENT_KEY_LENGTH",
    "Channel",
    "EventRegistry",
    "NotificationEvent",
]
