"""The single sign-on identity table: which provider account signs which
account in, without the HTTP side.

Applications own the concrete mapped class and its Alembic migration, as
with sessions and tokens::

    from inator_backend_kit.oidc_models import UUIDv7OidcIdentityMixin

    class OidcIdentity(Base, UUIDv7OidcIdentityMixin):
        __tablename__ = "oidc_identities"

Nothing here loads FastAPI, so an application layer that imports its ORM
models stays transport-free; :mod:`inator_backend_kit.oidc` (the routers,
which load FastAPI as the package is imported) and
:mod:`inator_backend_kit.oidc.models` export the same names.

An account is found by ``(issuer, subject)`` only. ``email`` is the last
address the provider sent, shown in Settings → Account; nothing looks an
account up by it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from .models import CreatedAtMixin, UUIDv7PrimaryKeyMixin


class _OidcIdentityFieldsMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin):
    users_table: str = "users"

    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String(320), nullable=True)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    @declared_attr.directive
    def __table_args__(cls) -> Any:
        table = cls.__tablename__
        return (
            UniqueConstraint("issuer", "subject", name=f"uq_{table}_issuer_subject"),
            UniqueConstraint("user_id", "issuer", name=f"uq_{table}_user_issuer"),
        )


class IntegerUserOidcIdentityMixin(_OidcIdentityFieldsMixin):
    """For applications whose ``users.id`` is an integer."""

    @declared_attr
    def user_id(cls) -> Mapped[int]:
        return mapped_column(
            Integer,
            ForeignKey(f"{cls.users_table}.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )


class UUIDv7OidcIdentityMixin(_OidcIdentityFieldsMixin):
    """For applications whose ``users.id`` is a UUID."""

    @declared_attr
    def user_id(cls) -> Mapped[UUID]:
        return mapped_column(
            Uuid(as_uuid=True),
            ForeignKey(f"{cls.users_table}.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )


class OidcIdentityPictureMixin:
    """The provider's picture that became the account avatar (optional).

    With it on the identity model, and an avatar model
    (``create_auth_bundle(avatar_model=...)``), each sign-in stores the ID
    token's ``picture`` as the account's avatar unless the account has one
    of its own (``inator_backend_kit.oidc.pictures``). Two nullable columns,
    added by a migration that only adds them:

    - ``picture_url``: the provider's picture URL the avatar was made from;
      the same URL at the next sign-in is not fetched again.
    - ``picture_sha256``: the SHA-256 of the avatar made from it. While the
      account's avatar has this digest it is the provider's; any other
      avatar is one the user chose, and is never replaced.
    """

    picture_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    picture_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class OidcIdentityRolesMixin:
    """Whether the account's admin role came from the provider's groups (optional).

    Needed by ``OIDC_ADMIN_GROUPS`` (the routers refuse to start without it):
    a single sign-on that makes a member of those groups an admin sets
    ``admin_from_groups``, and only an admin role so given is taken away
    when the account leaves the groups. An admin made at bootstrap, by
    another admin, or before the groups were set is never demoted by them.
    One boolean column, ``NOT NULL DEFAULT false``, added by a migration that
    only adds it.
    """

    admin_from_groups: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )


class BrowserSessionOidcMixin:
    """The provider's session a browser session belongs to (optional).

    On the application's browser-session model, next to its
    ``*BrowserSessionMixin``, with a migration that adds the one nullable,
    indexed column. A single sign-on records the ID token's ``sid`` claim
    (Authentik's: a digest of its own session) in ``oidc_sid``, and a
    back-channel logout naming that ``sid`` ends exactly the sessions it
    started (``POST /auth/oidc/{slug}/backchannel-logout``,
    ``OidcService.backchannel_logout``), with those of its ``sub`` that
    recorded none. Without it, a logout token ends every session single
    sign-on started for its ``sub``.
    """

    oidc_sid: Mapped[Optional[str]] = mapped_column(String(255), nullable=True, index=True)


__all__ = [
    "BrowserSessionOidcMixin",
    "IntegerUserOidcIdentityMixin",
    "OidcIdentityPictureMixin",
    "OidcIdentityRolesMixin",
    "UUIDv7OidcIdentityMixin",
]
