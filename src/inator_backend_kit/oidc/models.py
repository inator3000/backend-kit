"""The identity table: which provider account signs which account in.

Applications own the concrete mapped class and its Alembic migration, as
with sessions and tokens::

    class OidcIdentity(Base, IntegerUserOidcIdentityMixin):
        __tablename__ = "oidc_identities"

An account is found by ``(issuer, subject)`` only. ``email`` is the last
address the provider sent, shown in Settings → Account; nothing looks an
account up by it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from ..models import CreatedAtMixin, UUIDv7PrimaryKeyMixin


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
