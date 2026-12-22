"""Global search: one ``GET /search`` over the providers an application registers.

Each provider answers for one kind of record (an application's Things, its
lists, its classes) and usually wraps a list query the application already
has, so the search matches what its own pages find. The router asks the
providers in the registry's order, one after another on the request's
session, and answers one group per provider::

    registry = SearchRegistry([ThingsProvider(), ListsProvider()])
    app.include_router(
        create_search_router(SearchConfig(registry, context=get_thing_context, db=get_db)),
        prefix="/api",
    )

Isolation is the provider's to keep: it gets the verified
:class:`~inator_backend_kit.context.OperationContext` and filters by its
``workspace_id``. :func:`~inator_backend_kit.search_testing.search_isolation_problems`
checks it from a test. A provider limited to some roles is left out for the
others, without a word: the answer does not tell what exists.

No table: nothing about a search is stored.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from time import monotonic
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .api_models import StrictResponseModel
from .context import OperationContext
from .dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from .rate_limit import RATE_LIMITED, SlidingWindowRateLimiter
from .request_auth import get_request_auth_context
from .tokens import API_TOKEN_SCOPE_REFUSED, require_api_token_scope
from .validation import storable_text

logger = logging.getLogger(__name__)

SEARCH_TEXT_MAX_LENGTH = 200
SEARCH_LIMIT_MAX = 10
SEARCH_LIMIT_DEFAULT = 5
_KEY = re.compile(r"[a-z][a-z0-9_]{0,31}")
# A scheme (``javascript:``, ``https:``) before the first slash, a second
# slash or a backslash that a browser reads as one: all of them leave the app.
_OFF_APP = re.compile(r"^(?:[^/]*:|//|/\\|\\)")
_META_MAX_KEYS = 12
# Meta values, titles, subtitles and notes: a provider that hands over a
# note's body ships at most this much of it per hit.
_META_MAX_LENGTH = 200


def app_path_problem(url: str) -> str | None:
    """Why ``url`` is no path of this application's, or ``None`` when it is one.

    A hit opens in the same tab, so a provider must never hand the client an
    address on another origin.
    """

    if not isinstance(url, str) or not url.startswith("/"):
        return "a search URL must be a path starting with /"
    if _OFF_APP.match(url) or "\\" in url:
        return "a search URL must stay on the application"
    if any(unicodedata.category(char) == "Cc" for char in url):
        return "a search URL must not hold control characters"
    return None


def _checked_path(url: str | None, what: str) -> None:
    if url is None:
        return
    problem = app_path_problem(url)
    if problem is not None:
        raise ValueError(f"{what}: {problem}")


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchHit:
    """One row of a group: what the client shows and where it leads."""

    id: str
    title: str
    url: str
    subtitle: str | None = None
    icon: str | None = None
    score: float = 0.0
    meta: Mapping[str, str | int | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id or not self.title:
            raise ValueError("a search hit needs an id and a title")
        _checked_path(self.url, "SearchHit.url")
        if not 0.0 <= self.score <= 1.0:
            raise ValueError("a search hit's score is between 0 and 1")
        if len(self.meta) > _META_MAX_KEYS:
            raise ValueError(
                f"a search hit carries at most {_META_MAX_KEYS} meta values"
            )


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchRequest:
    """The text as typed (stripped) and how many hits each provider returns."""

    text: str
    limit: int = SEARCH_LIMIT_DEFAULT


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchResult:
    """A provider's answer: its best hits, how many it found in all when it
    knows, the page that shows them all, and a short note for the group."""

    hits: Sequence[SearchHit] = ()
    total: int | None = None
    more_url: str | None = None
    notice: str | None = None

    def __post_init__(self) -> None:
        _checked_path(self.more_url, "SearchResult.more_url")


@runtime_checkable
class SearchProvider(Protocol):
    """One kind of record the search finds.

    ``key`` names the group (and the client's scope, ``things:``), ``label``
    is its heading. ``roles`` limits it to members of those roles; ``None``
    lets every member who may read the workspace use it. ``search`` answers
    ``None`` when its group has no place for this text (a "Gone" group
    beside a query that already names a status): the answer has no group
    for it, as for a provider left out by role.
    """

    key: str
    label: str
    roles: frozenset[str] | None

    async def search(
        self, request: SearchRequest, *, context: OperationContext, db: Any
    ) -> SearchResult | None: ...


class SearchRegistry:
    """The providers of one application, in the order their groups are shown."""

    def __init__(self, providers: Iterable[SearchProvider]) -> None:
        self._providers: tuple[SearchProvider, ...] = tuple(providers)
        seen: set[str] = set()
        for provider in self._providers:
            if not isinstance(provider.key, str) or not _KEY.fullmatch(provider.key):
                raise ValueError(
                    f"search provider key {provider.key!r} must match {_KEY.pattern}"
                )
            if provider.key in seen:
                raise ValueError(f"two search providers share the key {provider.key!r}")
            if not provider.label:
                raise ValueError(f"search provider {provider.key!r} needs a label")
            seen.add(provider.key)

    @property
    def providers(self) -> tuple[SearchProvider, ...]:
        return self._providers

    def visible(
        self, context: OperationContext, keys: Iterable[str] | None = None
    ) -> tuple[SearchProvider, ...]:
        """The providers ``context`` may use, limited to ``keys`` when given."""

        wanted = None if keys is None else set(keys)
        return tuple(
            provider
            for provider in self._providers
            if (wanted is None or provider.key in wanted)
            and (provider.roles is None or context.role in provider.roles)
        )


def _folded(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(
        char for char in decomposed if not unicodedata.combining(char)
    ).strip()


def title_score(text: str, title: str, *, other_field: bool = False) -> float:
    """How well ``title`` matches ``text``, in any case and without accents.

    1.0 the whole title, 0.8 its start, 0.6 the start of one of its words,
    0.4 anywhere in it. A hit found by another field (a serial number, a
    note) scores 0.2 with ``other_field``, else 0.
    """

    needle = _folded(text)
    hay = _folded(title)
    if not needle:
        return 0.0
    if hay == needle:
        return 1.0
    if hay.startswith(needle):
        return 0.8
    if any(word.startswith(needle) for word in re.split(r"[\W_]+", hay) if word):
        return 0.6
    if needle in hay:
        return 0.4
    return 0.2 if other_field else 0.0


# Responses -----------------------------------------------------------------


class SearchHitOut(StrictResponseModel):
    id: str
    title: str
    subtitle: str | None
    url: str
    icon: str | None
    score: float
    meta: dict[str, str | int | None]


class SearchGroupOut(StrictResponseModel):
    key: str
    label: str
    hits: list[SearchHitOut]
    total: int | None
    more_url: str | None
    notice: str | None
    # unavailable: the provider failed (logged); timeout: the request's time
    # budget was spent before it was asked. The other groups still answer.
    error: Literal["unavailable", "timeout"] | None


class SearchOut(StrictResponseModel):
    query: str
    groups: list[SearchGroupOut]


def _hit_out(hit: SearchHit) -> SearchHitOut:
    meta = {
        str(key)[:_META_MAX_LENGTH]: value[:_META_MAX_LENGTH]
        if isinstance(value, str)
        else value
        for key, value in hit.meta.items()
    }
    return SearchHitOut(
        id=hit.id,
        title=hit.title[:_META_MAX_LENGTH],
        subtitle=None if hit.subtitle is None else hit.subtitle[:_META_MAX_LENGTH],
        url=hit.url,
        icon=hit.icon,
        score=hit.score,
        meta=meta,
    )


def _group(
    provider: SearchProvider,
    *,
    result: SearchResult | None = None,
    error: Literal["unavailable", "timeout"] | None = None,
    limit: int = SEARCH_LIMIT_DEFAULT,
) -> SearchGroupOut:
    hits = list(result.hits[:limit]) if result is not None else []
    return SearchGroupOut(
        key=provider.key,
        label=provider.label,
        hits=[_hit_out(hit) for hit in hits],
        total=result.total if result is not None else None,
        more_url=result.more_url if result is not None else None,
        notice=(
            result.notice[:_META_MAX_LENGTH]
            if result is not None and result.notice is not None
            else None
        ),
        error=error,
    )


class SearchCancelled(Exception):
    """Nobody waits for this search any more: its client hung up, or the
    same actor asked again (see :func:`create_search_router`)."""


# Stable ``detail.code`` of the 409 a cancelled search answers. Its client
# has usually gone already (an aborted fetch); one that has not, a second
# tab of the same actor, can simply ask again.
SEARCH_CANCELLED = "search_cancelled"
SEARCH_CANCELLED_RESPONSE = DependencyErrorResponse(
    409,
    "A newer search by the same actor, or the client hanging up, cancelled this one",
    codes=(SEARCH_CANCELLED,),
)


async def run_search(
    registry: SearchRegistry,
    request: SearchRequest,
    *,
    context: OperationContext,
    db: Any,
    keys: Iterable[str] | None = None,
    budget_seconds: float = 2.0,
    clock: Callable[[], float] = monotonic,
    stopped: Callable[[], Awaitable[bool]] | None = None,
) -> SearchOut:
    """Ask every provider ``context`` may use, in order, each in its own
    savepoint: one that fails leaves the transaction usable for the next.
    One that answers ``None`` has no group. Once ``budget_seconds`` have
    passed, the providers not asked yet answer ``timeout``. It is no
    deadline: a provider already asked runs to its end, bounded only by the
    application's ``statement_timeout``.

    ``stopped`` (the router passes whether its client hung up) is asked
    before each provider; once it answers ``True`` no further provider is
    asked and :class:`SearchCancelled` is raised. Cancelling the task that
    runs this stops the provider being asked and rolls its savepoint back.
    A statement cancelled mid-flight on PostgreSQL (asyncpg) is cancelled on
    the server too; SQLAlchemy then discards that connection, so the
    session's transaction ends with it and the session needs a rollback
    before its next use (the router's request is over by then anyway)."""

    started = clock()
    groups: list[SearchGroupOut] = []
    for provider in registry.visible(context, keys):
        if stopped is not None and await stopped():
            raise SearchCancelled
        if clock() - started > budget_seconds:
            groups.append(_group(provider, error="timeout"))
            continue
        try:
            async with db.begin_nested():
                result = await provider.search(request, context=context, db=db)
            if result is not None:
                groups.append(_group(provider, result=result, limit=request.limit))
        except Exception:
            logger.exception("search provider %r failed", provider.key)
            groups.append(_group(provider, error="unavailable"))
    return SearchOut(query=request.text, groups=groups)


@dataclass(frozen=True)
class SearchConfig:
    """Glue between ``GET {prefix}`` and one application.

    ``context`` is the application's workspace operation dependency (the
    same one its list routes read through: membership, role, an API token's
    workspaces), ``db`` its session dependency. The search reads every
    provider, so an API token needs the ``all`` scope, or one of
    ``token_scopes`` when the application lets a narrower one search too;
    others get 403 ``api_token_scope_insufficient``. Each actor may search
    ``rate_limit_per_minute`` times a minute.

    A search nobody waits for stops: a client that hangs up cancels its
    search, at once (the provider being asked is cancelled too). And one
    search per search box runs at a time: a request naming a ``client``
    (an id the search box picks, as ui-kit's ``createApiSearchSource``
    does) cancels the search still running for the same actor and
    ``client``, which a proxy may hide the hang-up of. A request without a
    ``client`` never cancels another, so a second tab or a script of the
    same user is left alone. A cancelled search answers 409
    ``search_cancelled``. The ``client`` rule holds per process: with
    several workers, only searches that land on the same worker cancel
    each other.
    """

    registry: SearchRegistry
    context: Callable[..., Any]
    db: Callable[..., Any]
    token_scopes: tuple[str, ...] = ()
    rate_limit_per_minute: int = 120
    budget_seconds: float = 2.0
    clock: Callable[[], float] = monotonic


def search_budget_seconds() -> float | None:
    """The route's time budget in place of ``SearchConfig.budget_seconds``.

    ``None``, the configured one. It is a dependency of the route so that a
    test of an application already built can lift the budget, which is wall
    clock: on a busy machine a search past it answers ``timeout`` for groups
    that would have had hits::

        app.dependency_overrides[search_budget_seconds] = lambda: float("inf")
    """

    return None


_ACTOR_STATE = "inator_search_actor"


def _actor_key(request: Request) -> str:
    return getattr(request.state, _ACTOR_STATE, "<anonymous>")


async def _hang_up(request: Request, work: asyncio.Task[Any]) -> None:
    """Cancel ``work`` once the client hangs up (an aborted fetch), as
    Starlette's ``StreamingResponse`` listens for it."""

    try:
        while (await request.receive())["type"] != "http.disconnect":
            pass
    except Exception:  # a receive that fails tells nothing; the search goes on
        return
    work.cancel()


async def _settled(work: asyncio.Task[Any]) -> None:
    """Wait until ``work`` is done, cancelled or not. Cancelled ourselves
    (the server shutting down), cancel ``work`` too and wait for it to undo
    its savepoint before the session is closed under it."""

    try:
        await asyncio.wait({work})
    except asyncio.CancelledError:
        work.cancel()
        await asyncio.wait({work})
        raise


def create_search_router(cfg: SearchConfig, *, prefix: str = "/search") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["search"])
    limiter = SlidingWindowRateLimiter(
        limit=cfg.rate_limit_per_minute,
        key_resolver=_actor_key,
        detail="Searching too fast; retry after the Retry-After delay",
        clock=cfg.clock,
    )
    running: dict[tuple[str, str], asyncio.Task[SearchOut]] = {}

    @router.get("", response_model=SearchOut)
    async def search(
        request: Request,
        q: Annotated[
            str,
            Query(
                min_length=1,
                max_length=SEARCH_TEXT_MAX_LENGTH,
                description="The text as typed; each provider reads it its own way",
            ),
            # A NUL or a lone surrogate no database compares: 422 naming q.
            storable_text(),
        ],
        limit: Annotated[
            int,
            Query(ge=1, le=SEARCH_LIMIT_MAX, description="Hits per provider"),
        ] = SEARCH_LIMIT_DEFAULT,
        providers: Annotated[
            str | None,
            Query(
                max_length=400,
                description="Comma-separated provider keys; left out: every provider",
            ),
        ] = None,
        client: Annotated[
            str | None,
            Query(
                min_length=1,
                max_length=64,
                pattern=r"^[A-Za-z0-9_-]+$",
                description=(
                    "The search box's own id: a newer search by the same actor"
                    " and client cancels this one; left out: never cancelled"
                    " by another search"
                ),
            ),
        ] = None,
        context: OperationContext = Depends(cfg.context),
        db: Any = Depends(cfg.db),
        budget_seconds: float | None = Depends(search_budget_seconds),
    ) -> SearchOut:
        # The context dependency authenticated the request: with the kit's
        # auth an API token's scopes are known by now. A narrow token
        # ("measurements") passes a narrow list route's dependency, but the
        # search reads every provider's titles.
        if get_request_auth_context(request) is not None:
            require_api_token_scope(request, *cfg.token_scopes)
        # Per actor, after the workspace check: one user's typing never
        # spends another's budget, and a refused caller spends nothing.
        setattr(request.state, _ACTOR_STATE, str(context.actor_id))
        limiter.check(request)
        text = q.strip()
        keys = (
            None if providers is None else [key.strip() for key in providers.split(",")]
        )
        if not text:
            visible = cfg.registry.visible(context, keys)
            return SearchOut(
                query="", groups=[_group(provider) for provider in visible]
            )
        work = asyncio.ensure_future(
            run_search(
                cfg.registry,
                SearchRequest(text=text, limit=limit),
                context=context,
                db=db,
                keys=keys,
                budget_seconds=(
                    cfg.budget_seconds if budget_seconds is None else budget_seconds
                ),
                clock=cfg.clock,
                # Between providers, before the watcher has had its turn.
                stopped=request.is_disconnected,
            )
        )
        watcher = asyncio.ensure_future(_hang_up(request, work))
        box = None if client is None else (_actor_key(request), client)
        if box is not None:
            previous = running.get(box)
            running[box] = work
            if previous is not None:
                previous.cancel()
        try:
            await _settled(work)
        finally:
            watcher.cancel()
            # A cancelled search settles after the one that replaced it took
            # its place: only the search still in the place leaves it.
            if box is not None and running.get(box) is work:
                del running[box]
        try:
            return work.result()
        except (asyncio.CancelledError, SearchCancelled):
            raise HTTPException(
                409,
                {
                    "code": SEARCH_CANCELLED,
                    "message": "A newer search or the client hanging up cancelled this one",
                },
            ) from None

    declare_dependency_error_responses(
        search, RATE_LIMITED, API_TOKEN_SCOPE_REFUSED, SEARCH_CANCELLED_RESPONSE
    )
    return router


__all__ = [
    "SEARCH_CANCELLED",
    "SEARCH_CANCELLED_RESPONSE",
    "SEARCH_LIMIT_DEFAULT",
    "SEARCH_LIMIT_MAX",
    "SEARCH_TEXT_MAX_LENGTH",
    "SearchCancelled",
    "SearchConfig",
    "SearchGroupOut",
    "SearchHit",
    "SearchHitOut",
    "SearchOut",
    "SearchProvider",
    "SearchRegistry",
    "SearchRequest",
    "SearchResult",
    "app_path_problem",
    "create_search_router",
    "run_search",
    "search_budget_seconds",
    "title_score",
]
