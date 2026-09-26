"""Readiness contributions for the shared ``/api/ready`` endpoint.

``setup_inator_app`` answers ``/api/ready`` with 503 while the database or any
registered check says the instance should not receive traffic.  A check that
returns :class:`NotReady` also explains why to whoever reads the ``/api/ready``
body, so "disk below reserve" can be told from "database down" without shell
access.  Liveness (``/api/health``) is deliberately not part of this: a
not-ready instance keeps running and serving what it still can.

This module has no transport dependency, so the checks an application builds
around it can live below its HTTP layer.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class NotReady:
    """A readiness check's explanation for refusing traffic.

    The reason is public: it is returned verbatim in the ``/api/ready`` body.
    Keep it to a stable code and a short operator-facing sentence, without
    paths, hostnames or other deployment details.
    """

    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str):
            raise TypeError("NotReady reason must be a string")
        if not self.reason or self.reason != self.reason.strip():
            raise ValueError(
                "NotReady reason must be non-empty and have no surrounding whitespace"
            )


ReadinessCheck = Callable[[Any], Awaitable[bool | NotReady | None]]
"""A readiness contributor: it receives the request-scoped database session.

``None`` or ``True`` means ready.  ``False`` or a raised exception means not
ready without a public reason.  :class:`NotReady` means not ready and says why.
"""


__all__ = ["NotReady", "ReadinessCheck"]
