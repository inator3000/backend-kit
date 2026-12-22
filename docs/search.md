# Global search (`inator_backend_kit.search`)

The ui-kit shell's search dialog (`/`, `Ctrl K`, or the bar's magnifier on a phone) asks
`GET /api/search?q=…` and shows one group per provider. The kit owns the route, the bounds,
the rate limit and the failure handling. The application owns the providers. A provider usually
wraps a list query the app already has, so the dialog finds what the app's own pages find.

```python
from inator_backend_kit.search import (
    SearchConfig, SearchHit, SearchRegistry, SearchRequest, SearchResult,
    create_search_router, title_score,
)

class ListsProvider:
    key = "lists"            # [a-z][a-z0-9_]{0,31}; also the client's scope "lists:"
    label = "Lists"
    roles = None             # or frozenset({"owner"}): left out for other roles

    async def search(self, request: SearchRequest, *, context, db) -> SearchResult:
        rows = await my_lists_named_like(db, context.workspace_id, request.text)  # FILTER BY WORKSPACE
        hits = sorted(
            (SearchHit(id=str(r.id), title=r.name, url=f"/lists/{r.id}", icon="lists",
                       score=title_score(request.text, r.name)) for r in rows),
            key=lambda hit: -hit.score,
        )
        return SearchResult(hits=hits, total=len(rows), more_url=None)

registry = SearchRegistry([ThingsProvider(), ListsProvider()])
app.include_router(create_search_router(SearchConfig(registry, context=get_app_context, db=get_db)),
                   prefix="/api")
```

## Contract

- `context` is the app's **workspace operation dependency**, the same one as its list routes.
  It covers membership, role and an API token's workspaces. Providers get the verified
  `OperationContext` and must filter by `context.workspace_id`.
- The search reads every provider, so an API token needs the `all` scope: a narrow token
  (`measurements`) that passes a narrow list route's dependency gets 403
  `api_token_scope_insufficient` here. `SearchConfig(token_scopes=("measurements",))` lets
  a narrower scope search too. Browser (JWT) requests pass; scopes narrow only API tokens.
  The check needs the kit's auth (`request_auth`); an app with its own auth enforces its
  scopes in `context`.
- Groups come back in registry order, and the router never re-sorts hits. Sort them in the
  provider, usually by `title_score` (1.0 whole title, 0.8 its start, 0.6 a word's start,
  0.4 inside, 0.2 another field) and then by your own order. The client shows a lone 1.0
  as the top hit.
- A provider answers `None` when its group has no place for the text, for example a "Gone"
  group beside a query that already names a status. The answer then has no group for it, as
  for a provider left out by role. A `SearchResult` with no hits is still a group: the client
  hides it unless it carries a `notice`.
- `SearchHit.url` and `SearchResult.more_url` must be paths of the app: they start with `/`,
  with no scheme, no `//` and no backslash. A hit that breaks this raises, and its group
  answers `error: "unavailable"`.
- Each provider runs in a SAVEPOINT. One that raises is logged and answers `unavailable`, and
  the next still reads, including on PostgreSQL, where a failed statement aborts the
  transaction otherwise. After `budget_seconds` (default 2), providers not yet asked answer
  `timeout`. The budget is no deadline: a provider already asked runs to its end, so bound
  a slow one with the app's `statement_timeout` (`EngineConfig(statement_timeout_seconds=…)`)
  and keep its query on an index. A provider cut off that way fails inside its savepoint: its
  group answers `unavailable` and the request still answers 200 (no 503 `database_busy` on
  this route).
- A search nobody waits for stops. The search dialog asks again on every keystroke and aborts
  the request before:
  - A client that hangs up cancels its search at once: the provider being asked is cancelled
    (on PostgreSQL its statement is cancelled on the server), and none after it is asked.
  - `client=<id>` names the search box (ui-kit's `createApiSearchSource` sends one per page
    load). A newer search by the same actor and `client` cancels the one still running, which
    covers a proxy that hides the hang-up. A request without `client` never cancels another,
    so a second tab or a script of the same user is left alone. The id is 1..64 of
    `A-Za-z0-9_-`. This rule holds per process: with several workers, only searches landing on
    the same worker cancel each other.
  - A cancelled search answers 409 `search_cancelled` (`SEARCH_CANCELLED`), read by nobody: its
    fetch was aborted. Its savepoint is rolled back and its connection leaves the request.
    SQLAlchemy discards a connection whose statement was cancelled mid-flight, so the pool
    opens a fresh one later. `run_search(stopped=...)` takes such a check for an app that calls
    it outside the router.
- Bounds: `q` 1..200 characters (stripped; a NUL or a lone surrogate is the usual 422 naming
  `q`, the kit's character policy `storable_text`, before any provider is asked), `limit`
  1..10 hits per group (default 5), titles, subtitles, notices and meta values cut at 200
  characters, and
  `providers=a,b` narrows the search (unknown keys are ignored). The limit is 120 requests a
  minute per actor, then 429 with `Retry-After`.
- Nothing is stored: there's no table, no history and no migration.

## Testing isolation

Seed the same records (same names) into two workspaces, then:

```python
from inator_backend_kit.search_testing import search_isolation_problems

assert await search_isolation_problems(
    registry, db=db, mine=context_a, theirs=context_b, texts=["ssd", "rack"]
) == []
```

The time budget is wall clock, so on a busy machine a test that compares two answers of
`GET /search` can see a `timeout` group in one of them. Lift it for the test, whatever budget
the application configured:

```python
from inator_backend_kit.search import search_budget_seconds

app.dependency_overrides[search_budget_seconds] = lambda: float("inf")
```

`search_isolation_problems` has no budget. It reports a hit id that both workspaces see, totals that differ between the twins, a provider
that failed for either workspace, and a text that finds nothing (which would prove nothing).
