"""A reference equipment table and the repository over it.

Each application declares its own mapped class and Alembic migration::

    class Equipment(Base, EquipmentRecordMixin, WorkspaceOwnedMixin):
        __tablename__ = "equipment"
        # Secrets encrypted at rest (the ``secrets`` extra):
        __equipment_secrets_type__ = EncryptedText(
            "equipment.secrets", keyring=KeyringFile.load
        )

and answers, per request, a factory of units of work over the request's
session, scoped by the columns it filters on::

    equipment_unit_of_work_factory(db, Equipment, scope={"workspace_id": context.workspace_id})

Without ``__equipment_secrets_type__`` the secrets column is plain text.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar, Optional
from uuid import UUID

from sqlalchemy import JSON, String, Text, delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, declared_attr, mapped_column
from sqlalchemy.types import TypeEngine

from ..models import CreatedAtMixin, UpdatedAtMixin, UUIDv7PrimaryKeyMixin
from ..uow import SQLAlchemyUnitOfWork
from .service import EquipmentContent, EquipmentRecord


class EquipmentRecordMixin(UUIDv7PrimaryKeyMixin, CreatedAtMixin, UpdatedAtMixin):
    """Columns of an equipment table.

    ``config`` holds the non-secret settings as JSON; ``secrets`` the secret
    ones as a JSON object in one text column of ``__equipment_secrets_type__``.
    """

    __equipment_secrets_type__: ClassVar[TypeEngine[Any] | None] = None

    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    @declared_attr
    def secrets(cls) -> Mapped[Optional[str]]:
        column_type = cls.__equipment_secrets_type__
        return mapped_column(column_type if column_type is not None else Text, nullable=True)


def _secrets_text(secrets: Mapping[str, str]) -> str | None:
    return json.dumps(dict(secrets), separators=(",", ":")) if secrets else None


def _secrets_of(text: str | None) -> dict[str, str]:
    if not text:
        return {}
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Stored equipment secrets are not a JSON object")
    return {str(key): str(item) for key, item in value.items()}


class SQLAlchemyEquipmentRepository:
    """:class:`EquipmentRepository` over a model with :class:`EquipmentRecordMixin`.

    ``scope`` maps column names to values: every read filters on them and
    every insert sets them. A write flushes and never commits: the unit of
    work that holds the session does (:class:`SQLAlchemyEquipmentUnitOfWork`).
    """

    def __init__(
        self,
        session: AsyncSession,
        model: type[EquipmentRecordMixin],
        *,
        scope: Mapping[str, Any] | None = None,
    ) -> None:
        self.session = session
        self.model = model
        self.scope = dict(scope or {})
        for column in self.scope:
            if not hasattr(model, column):
                raise ValueError(f"{model.__name__} has no scope column {column!r}")

    def _where(self) -> list[Any]:
        return [getattr(self.model, column) == value for column, value in self.scope.items()]

    async def _row(self, equipment_id: UUID, *, for_update: bool = False) -> Any:
        query = select(self.model).where(self.model.id == equipment_id, *self._where())
        if for_update:
            # FOR NO KEY UPDATE: updates of the row wait for each other, but a
            # row that references it (a state source remembering a retired
            # secret, from its own connection) can still be inserted.
            query = query.with_for_update(key_share=True)
        return (await self.session.execute(query)).scalar_one_or_none()

    @staticmethod
    def _record(row: Any) -> EquipmentRecord:
        return EquipmentRecord(
            id=row.id,
            provider_id=row.provider_id,
            name=row.name,
            notes=row.notes,
            config=dict(row.config or {}),
            secrets=_secrets_of(row.secrets),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def list_equipment(self) -> Sequence[EquipmentRecord]:
        rows = (
            await self.session.execute(
                select(self.model)
                .where(*self._where())
                .order_by(self.model.created_at, self.model.id)
            )
        ).scalars()
        return [self._record(row) for row in rows]

    async def get_equipment(
        self, equipment_id: UUID, *, for_update: bool = False
    ) -> EquipmentRecord | None:
        row = await self._row(equipment_id, for_update=for_update)
        return self._record(row) if row is not None else None

    async def add_equipment(self, content: EquipmentContent) -> EquipmentRecord:
        row = self.model(
            **self.scope,
            provider_id=content.provider_id,
            name=content.name,
            notes=content.notes,
            config=dict(content.config),
            secrets=_secrets_text(content.secrets),
        )
        self.session.add(row)
        await self.session.flush()
        await self.session.refresh(row)
        return self._record(row)

    async def replace_equipment(
        self, equipment_id: UUID, content: EquipmentContent
    ) -> EquipmentRecord | None:
        row = await self._row(equipment_id)
        if row is None:
            return None
        row.name = content.name
        row.notes = content.notes
        row.config = dict(content.config)
        row.secrets = _secrets_text(content.secrets)
        await self.session.flush()
        await self.session.refresh(row)
        return self._record(row)

    async def delete_equipment(self, equipment_id: UUID) -> bool:
        deleted = (
            await self.session.execute(
                delete(self.model)
                .where(self.model.id == equipment_id, *self._where())
                .returning(self.model.id)
            )
        ).scalar_one_or_none()
        return deleted is not None


class SQLAlchemyEquipmentUnitOfWork(SQLAlchemyUnitOfWork):
    """:class:`SQLAlchemyUnitOfWork` with ``equipment``, the scoped repository."""

    def __init__(
        self,
        session: AsyncSession,
        model: type[EquipmentRecordMixin],
        *,
        scope: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(session)
        self.equipment = SQLAlchemyEquipmentRepository(session, model, scope=scope)


def equipment_unit_of_work_factory(
    session: AsyncSession,
    model: type[EquipmentRecordMixin],
    *,
    scope: Mapping[str, Any] | None = None,
) -> Callable[[], SQLAlchemyEquipmentUnitOfWork]:
    """A fresh unit of work over ``session`` per call (``get_unit_of_work``)."""

    SQLAlchemyEquipmentRepository(session, model, scope=scope)  # refuse a bad scope now
    return lambda: SQLAlchemyEquipmentUnitOfWork(session, model, scope=scope)


__all__ = [
    "EquipmentRecordMixin",
    "SQLAlchemyEquipmentRepository",
    "SQLAlchemyEquipmentUnitOfWork",
    "equipment_unit_of_work_factory",
]
