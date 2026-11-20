"""Twin tenants: route tests that fail when a query loses its workspace filter.

:mod:`~inator_backend_kit.workspace_testing` checks isolation from the schema
side and probes every route with a neighbour's ids. A probe cannot see a list
route that forgot its filter while the neighbour's workspace is empty, or a
lookup by a natural key that finds the neighbour's row. Twin tenants can:

- seed two workspaces with **the same factory**, so both hold the same
  logins, names and URLs. A query without its filter then returns the
  neighbour's row, or two rows, instead of the empty list that hides the bug
  (:func:`seed_twin_tenants`);
- record everything tenant A can read and require that it does not change
  when B fills its workspace (:func:`read_snapshot`);
- send A's requests that name B's rows and require that each is refused and
  that not one column of B's rows changes, whatever the answer was
  (:func:`foreign_request_problems`, :func:`workspace_row_snapshot`).

How well a suite built on these protects the filters is measured by
``python -m inator_backend_kit.workspace_filter_sweep``.

Deprecated since 0.25.0, removed in 2.0: no application adopted it.
"""

from __future__ import annotations

import json
import warnings
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Generic, Protocol, TypeVar

from sqlalchemy import MetaData, select

from .workspace_testing import ProbeClient, ProbeRequest

warnings.warn(
    "inator_backend_kit.workspace_twin_testing is deprecated since 0.25.0 and will "
    "be removed in 2.0: no application adopted it",
    DeprecationWarning,
    stacklevel=2,
)

__all__ = [
    "TwinTenants",
    "foreign_request_problems",
    "read_snapshot",
    "seed_twin_tenants",
    "snapshot_differences",
    "workspace_row_snapshot",
]

_Tenant = TypeVar("_Tenant")


class _Executes(Protocol):
    async def execute(self, statement: Any) -> Any: ...


@dataclass(frozen=True, slots=True)
class TwinTenants(Generic[_Tenant]):
    """Two workspaces seeded alike: ``a`` acts, ``b`` is the neighbour."""

    a: _Tenant
    b: _Tenant


async def seed_twin_tenants(
    seed: Callable[[str], Awaitable[_Tenant]],
    *,
    only_b: Callable[[_Tenant], Awaitable[None]] | None = None,
    names: tuple[str, str] = ("tenant-a", "tenant-b"),
) -> TwinTenants[_Tenant]:
    """Seed two workspaces with one factory, so their natural keys collide.

    ``seed`` registers a user under the given name, fills that user's
    workspace and returns what the tests need of it (credentials, ids). It
    must write the same natural keys on every call: only the user name may
    differ. ``only_b`` then adds rows that A has no twin of, for the routes
    that select by a value instead of an id.

    Nothing here can check that the keys do collide. A factory that derives
    a login or a title from the user name seeds two workspaces that share
    nothing, and the tests built on them are green and see no leak. Keep
    the name out of every value the routes select by.
    """

    if names[0] == names[1]:
        raise ValueError("the two tenants need different names")
    a = await seed(names[0])
    b = await seed(names[1])
    if only_b is not None:
        await only_b(b)
    return TwinTenants(a=a, b=b)


async def read_snapshot(
    client: ProbeClient,
    reads: Iterable[str | ProbeRequest],
) -> dict[str, Any]:
    """What each read answers the client's tenant, by method, URL and body.

    A string is a ``GET`` of that path (a query string is not split off:
    pass a :class:`ProbeRequest` for query parameters or a ``POST`` that
    reads; its JSON body is part of the key). Every read must answer 200: a
    snapshot of error pages would compare equal for the wrong reason.
    """

    answers: dict[str, Any] = {}
    for read in reads:
        request = ProbeRequest("GET", read) if isinstance(read, str) else read
        key = f"{request.method} {request.url}"
        if request.json_body is not None:
            key += " " + json.dumps(request.json_body, sort_keys=True)
        if key in answers:
            raise ValueError(f"{key} is listed twice")
        response = await client(request)
        if response.status != 200:
            raise AssertionError(f"{key} answered {response.status}: {response.text[:200]}")
        try:
            answers[key] = json.loads(response.text)
        except ValueError:
            answers[key] = response.text
    return answers


async def workspace_row_snapshot(
    database: _Executes,
    metadata: MetaData,
    workspace_id: Any,
    *,
    workspace_field: str = "workspace_id",
) -> dict[str, list[dict[str, Any]]]:
    """Every column of every row that names the workspace, by table.

    ``database`` is an ``AsyncSession`` or ``AsyncConnection``. Every table
    of ``metadata`` with a ``workspace_field`` column is read, so a table
    added later is covered without touching the test. The workspace's own
    row is not among them (the ``workspaces`` table has an ``id``, not a
    ``workspace_id``): a route that renames or deletes a workspace needs its
    own check.
    """

    snapshot: dict[str, list[dict[str, Any]]] = {}
    for table in metadata.sorted_tables:
        if workspace_field not in table.c:
            continue
        order = list(table.primary_key.columns) or list(table.c)
        result = await database.execute(
            select(table).where(table.c[workspace_field] == workspace_id).order_by(*order)
        )
        snapshot[table.name] = [dict(row) for row in result.mappings()]
    return snapshot


def snapshot_differences(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """The keys (URLs or tables) whose value differs between two snapshots."""

    return sorted(
        key
        for key in before.keys() | after.keys()
        if key not in before or key not in after or before[key] != after[key]
    )


async def foreign_request_problems(
    client: ProbeClient,
    requests: Iterable[ProbeRequest],
    *,
    rows_of_neighbour: Callable[[], Awaitable[Mapping[str, Any]]],
    refusals: Collection[int] = (404,),
) -> list[str]:
    """Send A's requests that name B's rows; return one line per problem.

    Each request must be answered with one of ``refusals`` (404 unless the
    application documents another refusal for a foreign id), and
    ``rows_of_neighbour`` (usually :func:`workspace_row_snapshot` of B) must
    return the same before and after it: a route that answers 404 after it
    has written is as broken as one that answers 200.

    Raises ``ValueError`` when the neighbour's first snapshot holds no rows:
    a snapshot of the wrong workspace is empty before and after, and would
    report that nothing changed.
    """

    problems: list[str] = []
    before = await rows_of_neighbour()
    if not any(before.values()):
        raise ValueError(
            "the neighbour's snapshot holds no rows: seed the neighbour, and "
            "check which workspace rows_of_neighbour reads"
        )
    for request in requests:
        label = f"{request.method} {request.url}"
        response = await client(request)
        if response.status not in refusals:
            problems.append(
                f"{label} answered {response.status}, expected "
                f"{' or '.join(str(status) for status in sorted(refusals))}"
            )
        after = await rows_of_neighbour()
        changed = snapshot_differences(before, after)
        if changed:
            problems.append(f"{label} changed the neighbour's {', '.join(changed)}")
        before = after
    return problems
