"""A test helper for search providers: does any of them answer with another
workspace's records?

Seed **the same** records (same names, same serials) into two workspaces,
then::

    problems = await search_isolation_problems(
        registry, db=db, mine=context_a, theirs=context_b, texts=["ssd", "rack"]
    )
    assert problems == []

A provider that lost its workspace filter then returns the neighbour's ids
beside its own, which an empty neighbour would hide.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from .context import OperationContext
from .search import SEARCH_LIMIT_MAX, SearchRegistry, SearchRequest, run_search


async def _ids(
    registry: SearchRegistry, text: str, context: OperationContext, db: Any
) -> dict[str, tuple[set[str], int | None, str | None]]:
    out = await run_search(
        registry,
        SearchRequest(text=text, limit=SEARCH_LIMIT_MAX),
        context=context,
        db=db,
        budget_seconds=float("inf"),
    )
    return {
        group.key: ({hit.id for hit in group.hits}, group.total, group.error)
        for group in out.groups
    }


async def search_isolation_problems(
    registry: SearchRegistry,
    *,
    db: Any,
    mine: OperationContext,
    theirs: OperationContext,
    texts: Iterable[str],
) -> list[str]:
    """Problems found when ``mine`` and ``theirs`` search the same ``texts``:
    a shared hit id, a total that differs although both hold the same seed,
    a provider that failed, and a text that ``mine`` finds nothing for (the
    check would prove nothing)."""

    problems: list[str] = []
    for text in texts:
        a = await _ids(registry, text, mine, db)
        b = await _ids(registry, text, theirs, db)
        if not any(ids for ids, _total, _error in a.values()):
            problems.append(
                f"{text!r}: no provider found anything; seed records it matches"
            )
        # A provider failing for the twin would make both checks below vacuous.
        for key, (_ids_b, _total_b, error) in b.items():
            if error is not None:
                problems.append(
                    f"{text!r}: provider {key!r} answered {error} for the twin workspace"
                )
        for key, (ids, total, error) in a.items():
            if error is not None:
                problems.append(f"{text!r}: provider {key!r} answered {error}")
                continue
            other_ids, other_total, other_error = b.get(key, (set(), None, None))
            if other_error is not None:
                continue
            shared = ids & other_ids
            if shared:
                problems.append(
                    f"{text!r}: provider {key!r} returned {len(shared)} record(s) of both workspaces"
                )
            if key in b and total != other_total:
                problems.append(
                    f"{text!r}: provider {key!r} counted {total} in one workspace and "
                    f"{other_total} in its twin"
                )
    return problems


__all__ = ["search_isolation_problems"]
