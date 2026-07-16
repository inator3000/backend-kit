"""Request-local authentication metadata shared by auth and workspace deps."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from fastapi import Request


AuthKind = Literal["jwt", "api_token"]
_STATE_ATTRIBUTE = "inator_auth"


@dataclass(frozen=True)
class RequestAuthContext:
    """Authentication method and optional API-token row for this request.

    Authentication dependencies still return the application's ``User``
    model for source compatibility.  The extra metadata lives on
    ``request.state`` so workspace resolution can enforce an API token's
    workspace scope without changing every route signature.
    """

    kind: AuthKind
    user: Any
    api_token: Any | None = None


def set_request_auth_context(
    request: Request,
    *,
    kind: AuthKind,
    user: Any,
    api_token: Any | None = None,
) -> RequestAuthContext:
    context = RequestAuthContext(kind=kind, user=user, api_token=api_token)
    setattr(request.state, _STATE_ATTRIBUTE, context)
    return context


def get_request_auth_context(request: Request) -> RequestAuthContext | None:
    value = getattr(request.state, _STATE_ATTRIBUTE, None)
    return value if isinstance(value, RequestAuthContext) else None
