"""Scalar application-operation context shared by command/query handlers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias
from uuid import UUID

from .ids import EntityId


OperationAuthKind: TypeAlias = Literal["jwt", "api_token"]


@dataclass(frozen=True, slots=True, kw_only=True)
class OperationContext:
    """Verified scalar identity/scope passed into application handlers.

    ORM rows, FastAPI ``Request`` objects and database sessions deliberately do
    not belong here.  The transport layer constructs this value after auth and
    workspace membership have been verified.
    """

    actor_id: EntityId
    workspace_id: UUID
    role: str | None = None
    auth_kind: OperationAuthKind | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.actor_id, bool) or not isinstance(self.actor_id, int | UUID):
            raise TypeError("actor_id must be an integer or UUID")
        if not isinstance(self.workspace_id, UUID):
            raise TypeError("workspace_id must be a UUID")
        if self.role is not None and (
            not isinstance(self.role, str)
            or not self.role
            or self.role != self.role.strip()
        ):
            raise ValueError(
                "role must be a non-empty string without surrounding whitespace"
            )
        if self.auth_kind not in {None, "jwt", "api_token"}:
            raise ValueError("auth_kind must be 'jwt', 'api_token', or None")
        if self.request_id is not None and (
            not isinstance(self.request_id, str)
            or not self.request_id
            or self.request_id != self.request_id.strip()
            or len(self.request_id) > 255
        ):
            raise ValueError(
                "request_id must be a non-empty string of at most 255 characters"
            )


__all__ = ["OperationAuthKind", "OperationContext"]
