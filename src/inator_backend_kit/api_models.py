"""Typed response contracts for the shared FastAPI routes.

The shared routers return plain dictionaries so applications can keep their
SQLAlchemy models private.  These Pydantic models describe the stable wire
shape without changing that runtime representation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from .ids import EntityId


class ExtensibleResponseModel(BaseModel):
    """Response base that preserves project-specific projection fields."""

    model_config = ConfigDict(extra="allow")


class StrictResponseModel(BaseModel):
    """Canonical response model that rejects undocumented projection fields."""

    model_config = ConfigDict(extra="forbid")


class AuthMeCoreOut(ExtensibleResponseModel):
    """Fields emitted by every ``create_auth_bundle`` user projection."""

    id: EntityId
    username: str
    is_admin: bool


class AuthAccessTokenOut(StrictResponseModel):
    access_token: str


class AuthTokensOut(AuthAccessTokenOut):
    refresh_token: str


class InviteOut(StrictResponseModel):
    code: str
    note: str
    status: Literal["unused", "redeemed", "expired", "revoked"]
    created: str | None
    expires: str | None
    redeemed_at: str | None
    redeemed_as: str | None
    # When it was revoked, or deleted once expired: the list tells a revoked
    # invite from an expired one by it.
    revoked_at: str | None = None


class HashedInviteOut(StrictResponseModel):
    """An invite of a table that keeps only hashes (``code_hint`` column).

    ``code`` is the plaintext only in the answer that created the invite,
    the one time it can be shown; a list carries None and ``hint``, the
    code's last four characters. ``id`` names the invite to revoke it.
    """

    id: str
    code: str | None
    hint: str | None
    note: str
    status: Literal["unused", "redeemed", "expired", "revoked"]
    created: str | None
    expires: str | None
    redeemed_at: str | None
    redeemed_as: str | None
    revoked_at: str | None = None


class InviteSettingsOut(StrictResponseModel):
    """``GET /invites/settings``: what the caller's invite form may do."""

    can_create: bool
    # Deprecated, kept for older clients: both are INVITE_TTL_DAYS ("7d");
    # a POST cannot ask for longer ("never" and null where invites cannot expire).
    default_expires_in: str = Field(
        description="Deprecated: the invite lifetime, INVITE_TTL_DAYS.",
        json_schema_extra={"deprecated": True},
    )
    max_expires_in: str | None = Field(
        description="Deprecated: the invite lifetime, INVITE_TTL_DAYS.",
        json_schema_extra={"deprecated": True},
    )


class ApiTokenOut(ExtensibleResponseModel):
    id: str
    name: str
    prefix: str
    last4: str
    created: str | None
    last_used: str | None
    expires: str | None
    status: Literal["active", "expired"]


class ApiTokenCreatedOut(ApiTokenOut):
    plaintext: str


class TokenWhoamiOut(StrictResponseModel):
    """``GET /tokens/whoami``: the account a credential acts as.

    ``via`` says which credential answered; for an API token its name, expiry
    and workspace (None for a session, or a token of no workspace).
    """

    username: str
    via: Literal["api_token", "jwt"]
    token_name: str | None = None
    token_expires_at: datetime | None = None
    workspace_id: str | None = None


class OperationOkOut(StrictResponseModel):
    ok: bool


# The workspace projection stays open: it is merged into the extensible
# ``/auth/me`` answer, and applications subclass it to add their own fields.
class WorkspaceOut(BaseModel):
    id: UUID
    name: str
    # The two kinds every application's workspaces table allows.
    kind: Literal["personal", "shared"]
    role: Literal["owner", "editor", "viewer"]


class WorkspaceListOut(BaseModel):
    workspaces: list[WorkspaceOut]
    default_workspace_id: UUID | None
