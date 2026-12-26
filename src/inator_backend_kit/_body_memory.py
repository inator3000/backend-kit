"""How much memory the request bodies of one process may hold together.

A cap per body does not bound a process: a hundred bodies at the cap arrive as
easily as one, and a megabyte of ``{},{},{}`` becomes some 25 MB of Python
objects. :class:`SharePool` lets the bodies in flight take shares of one
budget and makes the next one wait for its turn.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

import anyio


# What one JSON value costs at most beside its text, and the text itself, which
# is decoded (up to four bytes a character) and kept as strings. Measured on
# CPython 3.14 over the densest bodies: `{}`, `[]`, `[1]`, `{"a":1}`, unique
# keys, short non-Latin strings.
_JSON_VALUE_BYTES = 96
_JSON_TEXT_FACTOR = 4


def json_value_bound(data: bytes) -> int:
    """At least as many as the JSON values that begin in ``data``.

    A value follows a ``[``, a ``{`` (with its key) or a comma, so counting
    those bytes bounds what parsing can build, without parsing. Those inside a
    string count too, which errs on the safe side.
    """

    return data.count(b",") + data.count(b"[") + data.count(b"{")


def parsed_json_bytes(body_bytes: int, values: int) -> int:
    """The most memory a JSON body of this size and value count parses into."""

    return _JSON_TEXT_FACTOR * body_bytes + _JSON_VALUE_BYTES * values


@dataclass(eq=False, slots=True)
class _Waiter:
    holder: object
    amount: int
    granted: anyio.Event = field(default_factory=anyio.Event)


class SharePool:
    """Shares of one budget, handed out in the order they were asked for.

    A holder may ask again while it holds a share (a body arrives in pieces).
    Holders that each wait for more would block one another for ever, so the
    one that has held a share longest is always served, over the limit if need
    be: somebody can always finish. That is also how a single share larger than
    the whole limit gets through, once nobody else holds one.
    """

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        # Insertion order is age: the first key has held a share longest.
        self._held: dict[object, int] = {}
        self._waiting: deque[_Waiter] = deque()

    def _is_oldest(self, holder: object) -> bool:
        return next(iter(self._held), holder) is holder

    def _fits(self, holder: object, amount: int) -> bool:
        return self.used + amount <= self.limit or self._is_oldest(holder)

    def _take(self, holder: object, amount: int) -> None:
        self.used += amount
        self._held[holder] = self._held.get(holder, 0) + amount

    async def acquire(self, holder: object, amount: int, *, timeout: float) -> bool:
        """Take a share, waiting up to ``timeout`` seconds; False when none
        came free. A cancelled wait takes nothing."""

        served_first = holder in self._held and self._is_oldest(holder)
        if served_first or (not self._waiting and self._fits(holder, amount)):
            self._take(holder, amount)
            return True
        waiter = _Waiter(holder, amount)
        self._waiting.append(waiter)
        try:
            with anyio.move_on_after(timeout):
                await waiter.granted.wait()
        except BaseException:
            if waiter.granted.is_set():
                # Granted and cancelled in the same turn of the loop.
                self._give_back(holder, amount)
            raise
        finally:
            if not waiter.granted.is_set():
                self._waiting.remove(waiter)
                # It may have been the one the others stood behind.
                self._serve()
        return waiter.granted.is_set()

    def _give_back(self, holder: object, amount: int) -> None:
        self.used -= amount
        self._held[holder] -= amount
        if not self._held[holder]:
            del self._held[holder]
        self._serve()

    def release(self, holder: object) -> None:
        """Give back everything ``holder`` has; harmless when it has nothing."""

        amount = self._held.pop(holder, None)
        if amount is not None:
            self.used -= amount
            self._serve()

    def _serve(self) -> None:
        # The oldest holder first, wherever it stands in the queue.
        oldest = next(iter(self._held), None)
        for waiter in [w for w in self._waiting if w.holder is oldest]:
            self._grant(waiter)
        while self._waiting and self._fits(
            self._waiting[0].holder, self._waiting[0].amount
        ):
            self._grant(self._waiting[0])

    def _grant(self, waiter: _Waiter) -> None:
        self._waiting.remove(waiter)
        self._take(waiter.holder, waiter.amount)
        waiter.granted.set()
