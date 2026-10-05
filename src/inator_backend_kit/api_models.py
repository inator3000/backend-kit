"""Typed response contracts for the shared FastAPI routes.

The shared routers return plain dictionaries so applications can keep their
SQLAlchemy models private.  These Pydantic models describe the stable wire
shape without changing that runtime representation.
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from .ids import EntityId


class ExtensibleResponseModel(BaseModel):
    """Response base that preserves project-specific projection fields."""

    model_config = ConfigDict(extra="allow")


class AuthMeCoreOut(ExtensibleResponseModel):
    """Fields emitted by every ``create_auth_bundle`` user projection."""

    id: EntityId
    username: str
    is_admin: bool


class AuthAccessTokenOut(BaseModel):
    access_token: str


class AuthTokensOut(AuthAccessTokenOut):
    refresh_token: str


class InviteOut(BaseModel):
    code: str
    note: str
    status: Literal["unused", "redeemed", "expired", "revoked"]
    created: str | None
    expires: str | None
    redeemed_at: str | None
    redeemed_as: str | None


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


class OperationOkOut(BaseModel):
    ok: bool


class WorkspaceOut(BaseModel):
    id: UUID
    name: str
    # The two kinds every application's workspaces table allows.
    kind: Literal["personal", "shared"]
    role: Literal["owner", "editor", "viewer"]


class WorkspaceListOut(BaseModel):
    workspaces: list[WorkspaceOut]
    default_workspace_id: UUID | None
