"""Test helpers that check workspace isolation from an application's suite.

Opt-in and meant to run in the application's own tests:

- :func:`find_unscoped_workspace_tables`: every table with a workspace column
  is either covered by the statement scope (its models subclass the owned
  mixin) or declared global by name with a reason. A new table that forgets
  the mixin turns the test red.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import Table
from sqlalchemy.orm import DeclarativeBase, registry as Registry

from .audit import _mapper_registry

__all__ = ["find_unscoped_workspace_tables"]

def find_unscoped_workspace_tables(
    models: Registry | type[DeclarativeBase],
    *,
    global_tables: Mapping[str, str] | None = None,
    owned_mixin: type | None = None,
    workspace_field: str = "workspace_id",
) -> list[str]:
    """Return one problem per table the statement scope would miss.

    Every table in the models' metadata that has a ``workspace_field`` column
    must be mapped only by subclasses of ``owned_mixin`` (default
    :class:`~inator_backend_kit.models.WorkspaceOwnedMixin`), or be named in
    ``global_tables`` with a non-empty reason (kit auth models such as
    workspace memberships and API tokens, deliberately global rows, infra
    tables). Core tables with no mapped model are reported too: the scope
    never filters them. A declaration that names no such table, or a table
    that is in fact scoped, is reported as stale. An empty list means clean.
    """

    if owned_mixin is None:
        from .models import WorkspaceOwnedMixin

        owned_mixin = WorkspaceOwnedMixin
    declared = dict(global_tables or {})
    mapper_registry = _mapper_registry(models)
    mappers_by_table: dict[Table, list[Any]] = {}
    for mapper in mapper_registry.mappers:
        for table in mapper.tables:
            mappers_by_table.setdefault(table, []).append(mapper)

    problems: list[str] = []
    workspace_tables: set[str] = set()
    for table in mapper_registry.metadata.sorted_tables:
        if workspace_field not in table.c:
            continue
        workspace_tables.add(table.name)
        mappers = mappers_by_table.get(table, [])
        unscoped = sorted(
            mapper.class_.__name__
            for mapper in mappers
            if not issubclass(mapper.class_, owned_mixin)
        )
        reason = declared.get(table.name)
        if reason is not None:
            if not reason.strip():
                problems.append(f"{table.name}: declared global without a reason")
            elif mappers and not unscoped:
                problems.append(
                    f"{table.name}: declared global but every model of it is "
                    f"scoped by {owned_mixin.__name__}; drop the declaration"
                )
            continue
        if not mappers:
            problems.append(
                f"{table.name}: has {workspace_field} but no mapped model, so "
                "the statement scope never filters it; declare it global "
                "with a reason"
            )
        elif unscoped:
            problems.append(
                f"{table.name}: {', '.join(unscoped)} has {workspace_field} "
                f"but is not a {owned_mixin.__name__}, so the statement scope "
                "does not filter it; add the mixin or declare the table "
                "global with a reason"
            )
    for name in sorted(set(declared) - workspace_tables):
        problems.append(
            f"{name}: declared global but there is no table of that name "
            f"with {workspace_field}; drop the declaration"
        )
    return problems
