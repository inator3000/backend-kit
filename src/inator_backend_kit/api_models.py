"""Typed response contracts for the shared FastAPI routes.

The shared routers return plain dictionaries so applications can keep their
SQLAlchemy models private.  These Pydantic models describe the stable wire
shape without changing that runtime representation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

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


class BrowserSessionOut(StrictResponseModel):
    """``GET /auth/sessions``: one live browser session of the signed-in account.

    ``current`` marks the session the request came from ("This device").
    ``last_active_at`` is its last sign-in or refresh, so it trails real use
    by at most the access-token lifetime. ``browser``, ``os`` and ``device``
    are read from ``user_agent``; it and ``ip_address`` are the browser's at
    its last refresh, and ``None`` for an application without
    ``BrowserSessionClientMixin`` or a session that has not refreshed since
    the application added it.

    ``auth_method`` is how the session signed in: ``password`` (a password
    sign-in or registration) or ``sso`` (single sign-on), and
    ``auth_provider`` the single sign-on provider's name (its login button's
    label, e.g. "Authentik"). Both are ``None`` for an application without
    ``BrowserSessionSignInMixin`` and for a session that started before it.
    """

    id: str
    current: bool
    created_at: datetime
    last_active_at: datetime
    expires_at: datetime
    ip_address: str | None = None
    user_agent: str | None = None
    browser: str | None = None
    os: str | None = None
    device: Literal["desktop", "mobile", "tablet"] | None = None
    auth_method: Literal["password", "sso"] | None = None
    auth_provider: str | None = None


class BrowserSessionsRevokedOut(StrictResponseModel):
    """``POST /auth/sessions/revoke-others``: how many sessions it signed out."""

    ok: bool
    revoked: int


# The workspace projection stays open: it is merged into the extensible
# ``/auth/me`` answer, and applications subclass it to add their own fields.
class WorkspaceOut(BaseModel):
    id: UUID
    name: str
    # The two kinds every application's workspaces table allows.
    kind: Literal["personal", "shared"]
    role: Literal["owner", "editor", "viewer"]
    # The workspace's picture (``/api/workspaces/<id>/avatar/<version>``,
    # ``inator_backend_kit.workspace_avatars``); null without one, or when the
    # application keeps no workspace pictures.
    avatar: str | None = None


class WorkspaceListOut(BaseModel):
    workspaces: list[WorkspaceOut]
    default_workspace_id: UUID | None
