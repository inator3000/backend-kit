"""Test helpers that check workspace isolation from an application's suite.

Two checks, both opt-in and meant to run in the application's own tests:

- :func:`find_unscoped_workspace_tables`: every table with a workspace column
  is either covered by the statement scope (its models subclass the owned
  mixin) or declared global by name with a reason. A new table that forgets
  the mixin turns the test red.
- :func:`run_cross_workspace_probes`: walks the application's OpenAPI document
  and calls every route that takes an id as workspace A with workspace B's
  ids. B's id must be indistinguishable from an id that never existed, and no
  response A gets may carry B's data.

The module needs no HTTP client library: the application passes two
:data:`ProbeClient` callables, for example :func:`asgi_probe_client`.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, unquote, urlencode

from sqlalchemy import Table
from sqlalchemy.orm import DeclarativeBase, registry as Registry

from .audit import _mapper_registry
from .ids import uuid7

__all__ = [
    "BodyVariants",
    "CrossWorkspaceProbeReport",
    "ProbeClient",
    "ProbeRequest",
    "ProbeResponse",
    "RouteIds",
    "asgi_probe_client",
    "find_unscoped_workspace_tables",
    "run_cross_workspace_probes",
]

_HTTP_METHODS = ("get", "put", "post", "delete", "patch")
# The kit's own pointer on an auth user (``User.default_workspace_id``):
# ``workspaces.py`` honours it only among the user's memberships, so it
# reaches no workspace's data and needs no declaration.
_DEFAULT_WORKSPACE_POINTER = "default_workspace_id"
_DEFAULT_REFUSALS = frozenset({400, 403, 404, 422})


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
    never filters them. A table without the column that references the
    workspace table (``owned_mixin.__workspace_table__``, ``workspaces``)
    under another name (``source_workspace_id``, ``owner_workspace``) is
    reported as well, since the scope filters ``workspace_field`` only,
    except the kit's own ``default_workspace_id`` pointer on a model built on
    the kit's auth user mixins. A declaration that names no such table, or a table that is in fact scoped,
    is reported as stale. An empty list means clean.
    """

    from .models import _AuthUserFieldsMixin

    if owned_mixin is None:
        from .models import WorkspaceOwnedMixin

        owned_mixin = WorkspaceOwnedMixin
    declared = dict(global_tables or {})
    mapper_registry = _mapper_registry(models)
    mappers_by_table: dict[Table, list[Any]] = {}
    for mapper in mapper_registry.mappers:
        for table in mapper.tables:
            mappers_by_table.setdefault(table, []).append(mapper)

    kit_user_tables = {
        table.name
        for table, mappers in mappers_by_table.items()
        if any(issubclass(mapper.class_, _AuthUserFieldsMixin) for mapper in mappers)
    }

    problems: list[str] = []
    workspace_tables: set[str] = set()
    pointer_only_tables: set[str] = set()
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
    workspace_table = getattr(owned_mixin, "__workspace_table__", "workspaces")
    for table in mapper_registry.metadata.sorted_tables:
        if workspace_field in table.c or table.name == workspace_table:
            continue
        references = sorted(
            {
                foreign_key.parent.name
                for foreign_key in table.foreign_keys
                if foreign_key.column.table.name == workspace_table
            }
        )
        if table.name in kit_user_tables and _DEFAULT_WORKSPACE_POINTER in references:
            references.remove(_DEFAULT_WORKSPACE_POINTER)
            if not references:
                pointer_only_tables.add(table.name)
        if not references:
            continue
        workspace_tables.add(table.name)
        reason = declared.get(table.name)
        if reason is not None:
            if not reason.strip():
                problems.append(f"{table.name}: declared global without a reason")
            continue
        problems.append(
            f"{table.name}: references {workspace_table} through "
            f"{', '.join(references)} but has no {workspace_field}, so the "
            "statement scope never filters it; add the mixin or declare the "
            "table global with a reason"
        )
    for name in sorted(set(declared) - workspace_tables):
        if name in pointer_only_tables:
            problems.append(
                f"{name}: declared global, but its only reference to "
                f"{workspace_table} is the kit's {_DEFAULT_WORKSPACE_POINTER}, "
                "which needs no declaration; drop the declaration"
            )
            continue
        problems.append(
            f"{name}: declared global but there is no table of that name "
            f"with {workspace_field}; drop the declaration"
        )
    return problems


@dataclass(frozen=True, slots=True)
class ProbeRequest:
    """One HTTP request of the probe runner.

    ``json_body`` is ``None`` for a request without a body.
    """

    method: str
    path: str
    query: tuple[tuple[str, str], ...] = ()
    json_body: Any = None

    @property
    def url(self) -> str:
        return f"{self.path}?{urlencode(self.query)}" if self.query else self.path


@dataclass(frozen=True, slots=True)
class ProbeResponse:
    status: int
    text: str


ProbeClient = Callable[[ProbeRequest], Awaitable[ProbeResponse]]
BodyBuilder = Callable[[Mapping[str, str]], Any]


@dataclass(frozen=True, slots=True)
class RouteIds:
    """B's and A's ids for one route, where a name means another entity."""

    foreign: Mapping[str, str] = field(default_factory=dict)
    own: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, init=False, slots=True)
class BodyVariants:
    """Several request bodies for one route, each probed on its own.

    For a body whose valid shape depends on a field (an expense names a
    category and no target wallet, a transfer the reverse): each variant is
    a value or a :data:`BodyBuilder`, carries the ids that are valid for it,
    and is probed with those ids only. Together they must carry every id
    field of the route's body schema.
    """

    variants: tuple[Any, ...]

    def __init__(self, *variants: Any) -> None:
        if not variants:
            raise ValueError("BodyVariants needs at least one body")
        object.__setattr__(self, "variants", variants)


def asgi_probe_client(
    app: Callable[..., Awaitable[None]],
    *,
    headers: Mapping[str, str],
    host: str = "testserver",
    scheme: str = "http",
    stream_seconds: float = 2.0,
) -> ProbeClient:
    """A :data:`ProbeClient` that calls an ASGI app in process.

    ``headers`` authenticate the caller and select its workspace (for
    example ``Authorization`` and ``X-Workspace-ID``); ``host`` and
    ``scheme`` must pass the app's trusted-host and origin checks.
    An exception the app raises after sending its 500 (Starlette's
    server-error handling) gives that 500, as an HTTP client would see it.

    The client hangs up as a browser does: once the whole body has come.
    A stream that has not ended ``stream_seconds`` after its answer started
    (server-sent events never end) is hung up on then, and its text is what
    came until that moment.
    """

    base_headers = {"host": host, **{k.lower(): v for k, v in headers.items()}}

    async def call(request: ProbeRequest) -> ProbeResponse:
        body = b""
        request_headers = dict(base_headers)
        if request.json_body is not None:
            body = json.dumps(request.json_body).encode()
            request_headers["content-type"] = "application/json"
        request_headers["content-length"] = str(len(body))
        delivered = False
        # Set once the client hangs up: the whole body came, or a stream
        # ran ``stream_seconds`` past its start. A route that stops work for
        # a client who hung up (the kit's search) answers the probe as it
        # answers a browser.
        gone = asyncio.Event()
        cap: asyncio.TimerHandle | None = None

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                await gone.wait()
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        messages: list[dict[str, Any]] = []

        async def send(message: dict[str, Any]) -> None:
            nonlocal cap
            messages.append(message)
            if message["type"] == "http.response.start":
                cap = asyncio.get_running_loop().call_later(stream_seconds, gone.set)
            elif message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                gone.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": scheme,
            # The runner's path is the encoded form a client sends; a server
            # hands the application the decoded one.
            "path": unquote(request.path),
            "raw_path": request.path.encode(),
            "query_string": urlencode(request.query).encode(),
            "root_path": "",
            "headers": [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in request_headers.items()
            ],
            "client": ("127.0.0.1", 50000),
            "server": (host, 443 if scheme == "https" else 80),
        }
        try:
            await app(scope, receive, send)
        except Exception:
            # Starlette sends its 500 and then re-raises for the server log;
            # a client sees only the 500, and so does the probe.
            if not any(m["type"] == "http.response.start" for m in messages):
                raise
        finally:
            if cap is not None:
                cap.cancel()
        start = next(m for m in messages if m["type"] == "http.response.start")
        payload = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )
        return ProbeResponse(start["status"], payload.decode("utf-8", "replace"))

    return call


@dataclass(frozen=True, slots=True)
class CrossWorkspaceProbeReport:
    """What :func:`run_cross_workspace_probes` checked and found.

    Route keys are ``"METHOD /path/{template}"`` as in the OpenAPI document.
    ``unprobed`` names the non-GET routes that take no id in their path,
    query or JSON body and have no entry in ``bodies``: nothing was sent.
    """

    problems: tuple[str, ...]
    probed: tuple[str, ...]
    listed: tuple[str, ...]
    excluded: tuple[str, ...]
    unprobed: tuple[str, ...] = ()

    def assert_clean(self) -> None:
        """Raise unless no problem was found and every route was probed.

        A route in ``unprobed`` was sent nothing, so nothing is known of it;
        give it a body in ``bodies`` or exclude it with a reason.
        """

        found = [
            *self.problems,
            *(
                f"{key}: unprobed: it takes no id the runner knows of and was "
                "sent nothing; give a body in bodies that carries the ids it "
                "takes, or exclude it with a reason"
                for key in self.unprobed
            ),
        ]
        if found:
            raise AssertionError(
                f"{len(found)} cross-workspace problem(s):\n"
                + "\n".join(f"- {problem}" for problem in found)
            )


@dataclass(slots=True)
class _Route:
    key: str
    method: str
    path: str
    path_params: list[str] = field(default_factory=list)
    required_query: list[str] = field(default_factory=list)
    optional_query: list[str] = field(default_factory=list)
    body_required: bool = False
    body_fields: list[str] = field(default_factory=list)


def _resolve_ref(openapi: Mapping[str, Any], node: Any, seen: set[str]) -> Any:
    while isinstance(node, Mapping) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen or not ref.startswith("#/"):
            return None
        seen.add(ref)
        target: Any = openapi
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part) if isinstance(target, Mapping) else None
        node = target
    return node


def _json_body_fields(
    openapi: Mapping[str, Any], operation: Mapping[str, Any]
) -> list[str]:
    """Property names anywhere in the operation's JSON request body schema."""

    seen: set[str] = set()
    body = _resolve_ref(openapi, operation.get("requestBody"), seen)
    if not isinstance(body, Mapping):
        return []
    media = body.get("content", {}).get("application/json", {})
    names: list[str] = []
    pending = [media.get("schema")]
    while pending:
        schema = _resolve_ref(openapi, pending.pop(), seen)
        if not isinstance(schema, Mapping):
            continue
        for name, sub in schema.get("properties", {}).items():
            names.append(name)
            pending.append(sub)
        for combinator in ("allOf", "anyOf", "oneOf"):
            pending.extend(schema.get(combinator, []))
        pending.extend(
            schema[key]
            for key in ("items", "additionalProperties")
            if isinstance(schema.get(key), Mapping)
        )
    return list(dict.fromkeys(names))


@dataclass(slots=True)
class _Plan:
    route: _Route
    url_ids: list[str]
    body_ids: list[str]
    query_names: list[str]
    body: Any
    variant: int | None
    foreign: dict[str, str]
    own: dict[str, str]

    @property
    def label(self) -> str:
        if self.variant is None:
            return self.route.key
        return f"{self.route.key} (body {self.variant + 1})"

    def url_names(self) -> list[str]:
        return (
            self.query_names
            + [n for n in self.route.required_query if n in self.url_ids]
            + [n for n in self.route.optional_query if n in self.url_ids]
        )


def _routes(openapi: Mapping[str, Any]) -> list[_Route]:
    routes = []
    for path, item in sorted(openapi.get("paths", {}).items()):
        shared = item.get("parameters", [])
        for method in _HTTP_METHODS:
            operation = item.get(method)
            if operation is None:
                continue
            route = _Route(f"{method.upper()} {path}", method.upper(), path)
            parameters = {
                (p["in"], p["name"]): p
                for p in (*shared, *operation.get("parameters", []))
                if "in" in p and "name" in p
            }
            for (location, name), parameter in parameters.items():
                if location == "path":
                    route.path_params.append(name)
                elif location == "query":
                    target = (
                        route.required_query
                        if parameter.get("required")
                        else route.optional_query
                    )
                    target.append(name)
            request_body = _resolve_ref(openapi, operation.get("requestBody"), set())
            route.body_required = bool(
                isinstance(request_body, Mapping) and request_body.get("required")
            )
            route.body_fields = _json_body_fields(openapi, operation)
            routes.append(route)
    return routes


def _request(
    route: _Route,
    values: Mapping[str, str],
    query_names: Iterable[str],
    body: Any,
) -> ProbeRequest:
    path = route.path
    for name in route.path_params:
        path = path.replace("{" + name + "}", quote(str(values[name]), safe=""))
    query = tuple((name, str(values[name])) for name in query_names)
    return ProbeRequest(route.method, path, query, body)


async def run_cross_workspace_probes(
    openapi: Mapping[str, Any],
    *,
    client_a: ProbeClient,
    client_b: ProbeClient,
    foreign_ids: Mapping[str, str],
    foreign_markers: Iterable[str],
    own_ids: Mapping[str, str] | None = None,
    shared_values: Mapping[str, str] | None = None,
    bodies: Mapping[str, Any | BodyBuilder | BodyVariants] | None = None,
    excluded: Mapping[str, str] | None = None,
    route_ids: Mapping[str, RouteIds] | None = None,
    refusal_statuses: Iterable[int] = _DEFAULT_REFUSALS,
    absent_id: Callable[[str], str] | None = None,
    normalize: Callable[[str], str] | None = None,
    fresh_own_ids: Callable[
        [str], Mapping[str, str] | Awaitable[Mapping[str, str]]
    ]
    | None = None,
) -> CrossWorkspaceProbeReport:
    """Call every id-taking route as workspace A with workspace B's ids.

    The application supplies:

    - ``client_a``/``client_b``: callers authenticated into workspaces A and
      B (see :func:`asgi_probe_client`);
    - ``foreign_ids``: B's ids by parameter name, path and query parameters
      and JSON body fields alike (``{"envelope_id": ...,
      "target_envelope_id": ...}``). A body field whose name is here makes
      the route an id route. Workspace B should hold a twin of every entity
      a route can name;
    - ``foreign_markers``: strings that appear only in B's data (names,
      notes). Each must appear in at least one response B gets, or the
      check would prove nothing;
    - ``own_ids``: A's ids by parameter name, optional. When a route takes
      several ids and A's are known, each id is probed on its own with the
      others set to A's (A's source, B's target);
    - ``shared_values``: values for parameters that are not workspace ids
      (``{"year": "2026"}``). A JSON body field whose name ends in ``_id``
      or ``_ids``, or is ``ids``, must be in ``foreign_ids`` or here (any
      value: the runner only reads the name), or the route is a problem
      until excluded. A list field ``thing_ids`` carries ``thing_id`` when
      that is in ``foreign_ids``: some body must then put ``ids["thing_id"]``
      in it, so ``{"thing_ids": []}`` is a problem;
    - ``bodies``: request bodies by route key (``"POST /api/x/{id}/merge"``),
      a value, a callable that receives the ids of the request, or
      :class:`BodyVariants` of those, each probed with the ids it carries.
      A route with a required body and none given is a problem, since a 422
      for the missing body proves nothing, and so is a route whose body
      names an id but has no entry here. Some body must carry ``ids[name]``
      for each id field of the schema (change with it). A non-GET route
      with no id anywhere is probed only when it has an entry here (its
      callable then gets B's ids, and never-existing ones for the
      comparison); otherwise it is named in the report's ``unprobed``,
      which ``assert_clean`` refuses until the route is excluded with a
      reason ("takes no ids" is one);
    - ``excluded``: route keys to skip, each with a non-empty reason;
    - ``route_ids``: :class:`RouteIds` by route key, for a name that means
      another entity on that route (``parent_id`` is a category on one
      route and an envelope on another). They replace ``foreign_ids`` and
      ``own_ids`` entries for that route only;
    - ``fresh_own_ids``: called with the route key right before each write
      control (once per body variant), sync or async; the ids it returns
      replace A's for that control only. Seed a fresh row of A's there, so
      a control that deletes or merges consumes its own row and never one
      that a later control needs.

    Checks, each reported as one problem string:

    - every path parameter, every required query parameter and every JSON
      body field ending in ``_id`` has a value in ``foreign_ids`` or
      ``shared_values``, unless the route is excluded;
    - as A, a request with B's id answers the same status and body (ids
      replaced by placeholders, then ``normalize``) as the same request with
      an id that never existed. A route that tells B's ids apart from absent
      ones leaks their existence even when it returns no data. When the id
      is a path parameter, a required query parameter or a body field, the
      status must also be one of ``refusal_statuses`` (400/403/404/422); an
      optional filter (``?envelope_id=``) may answer 200, as it does for any
      unknown id;
    - for GET routes, B gets a 2xx with its own ids, so a 404 for A is not a
      typo in ``foreign_ids``;
    - every foreign id a probe sends appears in a response B gets or in a
      read B made with it that answered 2xx: an id only write routes take,
      if it never existed, is refused for A exactly like the never-existing
      one it is compared with;
    - every GET route without ids (lists, reports, dashboards) answers A
      below 500 and without a B marker; so does every probe;
    - B's GET responses are the same after A's probes as before: A's
      writes with B's ids changed nothing of B's;
    - every probed write (each body variant) answers 2xx when sent with A's
      own ids, after the probes and B's snapshot, DELETEs last; a write
      whose ids are not all in ``own_ids`` is a problem, since a request
      A's own ids do not get through is refused for B's id and a
      never-existing one alike.

    Use a database that only this test writes to. The runner sends real
    writes (PATCH, DELETE, POST) with B's ids; A's own rows named in
    ``own_ids`` may change if a route leaks.
    """

    own = dict(own_ids or {})
    shared = dict(shared_values or {})
    bodies = dict(bodies or {})
    excluded = dict(excluded or {})
    overrides = dict(route_ids or {})
    refusals = frozenset(refusal_statuses)
    markers = [marker for marker in foreign_markers if marker]
    make_absent = absent_id or (lambda _name: str(uuid7()))
    clean = normalize or (lambda text: text)

    problems: list[str] = []
    probed: list[str] = []
    listed: list[str] = []
    skipped: list[str] = []
    unprobed: list[str] = []
    routes = _routes(openapi)
    known = {route.key for route in routes}

    for key, reason in sorted(excluded.items()):
        if key not in known:
            problems.append(f"{key}: excluded but not in the OpenAPI document")
        elif not reason or not reason.strip():
            problems.append(f"{key}: excluded without a reason")
    for key in sorted(set(bodies) - known):
        problems.append(f"{key}: has a body but is not in the OpenAPI document")
    for key in sorted(set(overrides) - known):
        problems.append(f"{key}: has route_ids but is not in the OpenAPI document")

    def leaked(text: str) -> list[str]:
        return [marker for marker in markers if marker in text]

    def variants_of(key: str) -> list[Any]:
        entry = bodies.get(key)
        return list(entry.variants) if isinstance(entry, BodyVariants) else [entry]

    def body_from(spec: Any, ids: Mapping[str, str]) -> Any:
        return spec(ids) if callable(spec) else spec

    # Requests B sends with its own ids: the controls and the snapshot.
    b_reads: list[tuple[str, ProbeRequest, bool]] = []
    plans: list[_Plan] = []
    for route in routes:
        if route.key in excluded:
            skipped.append(route.key)
            continue
        override = overrides.get(route.key, RouteIds())
        foreign = {**foreign_ids, **override.foreign}
        route_own = {**own, **override.own}
        missing = [
            name
            for name in (*route.path_params, *route.required_query)
            if name not in foreign and name not in shared
        ]
        if missing:
            problems.append(
                f"{route.key}: no value for {', '.join(missing)}: add B's id "
                "to foreign_ids, a value to shared_values, or exclude the "
                "route with a reason"
            )
            continue
        unnamed = [
            name
            for name in route.body_fields
            if _names_ids(name)
            and name not in shared
            and _foreign_id_name(name, foreign) is None
        ]
        if unnamed:
            problems.append(
                f"{route.key}: no value for body field {', '.join(unnamed)}: "
                "add B's id to foreign_ids, name a field that holds no "
                "workspace id in shared_values, or exclude the route with a "
                "reason"
            )
            continue
        required_ids = [
            name
            for name in (*route.path_params, *route.required_query)
            if name in foreign
        ]
        optional_ids = [name for name in route.optional_query if name in foreign]
        url_ids = required_ids + optional_ids
        body_ids = list(
            dict.fromkeys(
                id_name
                for field_name in route.body_fields
                if (id_name := _foreign_id_name(field_name, foreign)) is not None
                and id_name not in url_ids
            )
        )
        if route.key not in bodies and body_ids:
            problems.append(
                f"{route.key}: names {', '.join(body_ids)} in its body; give "
                "a body in bodies that carries ids[...] for each, or exclude "
                "the route with a reason"
            )
            continue
        if route.body_required and route.key not in bodies:
            if url_ids or route.method == "GET":
                problems.append(
                    f"{route.key}: takes a required body; give one in bodies "
                    "(a 422 for a missing body proves nothing) or exclude it"
                )
            else:
                unprobed.append(route.key)
            continue
        query_names = [name for name in route.required_query if name not in foreign]
        variants = variants_of(route.key)
        numbered = isinstance(bodies.get(route.key), BodyVariants)
        route_plans: list[_Plan] = []
        if route.key in bodies:
            # A variant carries an id when its body changes with it. Each
            # variant is probed with the ids it carries, so a type-dependent
            # body (an expense has no target, a transfer no category) can be
            # valid in every request instead of carrying every id at once.
            # A body may also carry an id in a free-form field (`ref`), with
            # or without id fields in its schema: every name is tried.
            candidates = [name for name in foreign if name not in url_ids]
            values = {**shared, **foreign}
            carried_by_any: set[str] = set()
            for index, spec in enumerate(variants):
                carried = [
                    name
                    for name in candidates
                    if body_from(spec, values)
                    != body_from(spec, {**values, name: make_absent(name)})
                ]
                carried_by_any.update(carried)
                if url_ids or carried:
                    route_plans.append(
                        _Plan(
                            route,
                            url_ids,
                            carried,
                            query_names,
                            spec,
                            index if numbered else None,
                            foreign,
                            route_own,
                        )
                    )
            for name in body_ids:
                if name not in carried_by_any:
                    problems.append(
                        f"{route.key}: its body schema has {name}, but no body "
                        f"in bodies carries ids[{name!r}]; add one that does "
                        "(BodyVariants for bodies that differ by type) or "
                        "exclude the route with a reason"
                    )
            if not url_ids and not carried_by_any and not body_ids:
                problems.append(
                    f"{route.key}: has a body in bodies, but neither it nor the "
                    "path or query carries an id, so nothing can be probed or "
                    "controlled; exclude the route with a reason or drop the "
                    "entry"
                )
        elif url_ids:
            route_plans = [
                _Plan(route, url_ids, [], query_names, None, None, foreign, route_own)
            ]
        if route.method == "GET" and not required_ids:
            # A list, report or dashboard: no B data in A's answer.
            request = _request(route, shared, query_names, body_from(variants[0], {}))
            b_reads.append((route.key, request, False))
            response = await client_a(request)
            listed.append(route.key)
            if response.status >= 500:
                problems.append(f"{route.key}: A got {response.status}")
            if found := leaked(response.text):
                problems.append(f"{route.key}: A's response carries B's {found}")
        if route_plans:
            plans.extend(route_plans)
            if route.method == "GET" and url_ids:
                values = {**shared, **foreign}
                request = _request(
                    route,
                    values,
                    query_names
                    + [n for n in route.required_query if n in url_ids]
                    + optional_ids,
                    body_from(variants[0], values),
                )
                b_reads.append((route.key, request, True))
        elif route.method != "GET" and route.key not in bodies:
            unprobed.append(route.key)

    b_before: dict[tuple[str, str], ProbeResponse] = {}
    for key, request, is_control in b_reads:
        response = await client_b(request)
        b_before[(key, request.url)] = response
        if is_control and not 200 <= response.status < 300:
            problems.append(
                f"{key} ({request.url}): B got {response.status} for its own "
                "ids, so A's refusal proves nothing; check foreign_ids"
            )
    seen_by_b = "\n".join(response.text for response in b_before.values())
    # A foreign id that never existed (a typo, an old fixture) is refused
    # like the never-existing id it is compared with, so each probed id
    # must be one B reads: in a response B gets, or in a read B made by it.
    # Whole values only: "2" is inside "12" and every date, yet names nothing.
    ids_seen_by_b: set[str] = set()
    for response in b_before.values():
        ids_seen_by_b |= _text_tokens(response.text)
    for key, request, is_control in b_reads:
        if is_control and 200 <= b_before[(key, request.url)].status < 300:
            ids_seen_by_b |= _id_tokens(request.url)
            ids_seen_by_b |= _json_tokens(request.json_body)
    unconfirmed: dict[tuple[str, str], list[str]] = {}
    for plan in plans:
        for name in plan.url_ids + plan.body_ids:
            value = str(plan.foreign[name])
            if value not in ids_seen_by_b:
                unconfirmed.setdefault((name, value), []).append(plan.route.key)
    for (name, value), keys in unconfirmed.items():
        problems.append(
            f"B's {name} {value!r} (used by {', '.join(dict.fromkeys(keys))}) is "
            "in no response B gets, and no route B reads by it answered B, so "
            "A's refusal of it may compare two ids that never existed; check "
            "foreign_ids, or give B a read that lists or returns it"
        )
    if not markers:
        problems.append("no foreign_markers given")
    for marker in markers:
        if marker not in seen_by_b:
            problems.append(
                f"marker {marker!r} is in no response B gets, so its absence "
                "from A's responses proves nothing"
            )

    for plan in plans:
        route = plan.route
        foreign, own = plan.foreign, plan.own
        if route.key not in probed:
            probed.append(route.key)
        route_ids = plan.url_ids + plan.body_ids
        required = {
            *(n for n in plan.url_ids if n not in route.optional_query),
            *plan.body_ids,
        }
        if len(route_ids) > 1 and all(name in own for name in route_ids):
            groups = [[name] for name in route_ids]
        else:
            groups = [route_ids]
        names = plan.url_names()
        base = {**shared, **foreign, **{n: own[n] for n in route_ids if n in own}}
        for varied in groups:
            foreign_values = {**base, **{n: foreign[n] for n in varied}}
            absent_values = {**base, **{n: make_absent(n) for n in varied}}
            label = f"{plan.label} [{', '.join(varied)} = B's]"
            absent_response = await client_a(
                _request(
                    route, absent_values, names, body_from(plan.body, absent_values)
                )
            )
            foreign_response = await client_a(
                _request(
                    route, foreign_values, names, body_from(plan.body, foreign_values)
                )
            )
            if found := leaked(foreign_response.text):
                problems.append(f"{label}: A's response carries B's {found}")
            # An optional filter may answer as it does for any unknown id
            # (an empty list); an id the route needs must be refused.
            if (
                any(name in required for name in varied)
                and foreign_response.status not in refusals
            ):
                problems.append(
                    f"{label}: A got {foreign_response.status}, expected one "
                    f"of {sorted(refusals)}"
                )
            foreign_seen = (
                foreign_response.status,
                _placeholders(foreign_response.text, foreign_values, varied, clean),
            )
            absent_seen = (
                absent_response.status,
                _placeholders(absent_response.text, absent_values, varied, clean),
            )
            if foreign_seen != absent_seen:
                problems.append(
                    f"{label}: A can tell B's id from one that never existed "
                    f"({foreign_response.status} {_excerpt(foreign_response.text)}"
                    f" vs {absent_response.status} "
                    f"{_excerpt(absent_response.text)})"
                )

    for key, request, _control in b_reads:
        before = b_before[(key, request.url)]
        after = await client_b(request)
        if (before.status, clean(before.text)) != (after.status, clean(after.text)):
            problems.append(
                f"{key} ({request.url}): B's response changed while A probed "
                "with B's ids"
            )

    # Positive controls: A's own request must succeed, or a refusal of B's id
    # may be the body's or the request's fault rather than isolation. They
    # write to A only, after every probe and B's snapshot; DELETEs go last so
    # they do not remove what another control needs.
    writes = [plan for plan in plans if plan.route.method != "GET"]
    writes.sort(key=lambda plan: plan.route.method == "DELETE")
    for plan in writes:
        route_ids = plan.url_ids + plan.body_ids
        own = dict(plan.own)
        if fresh_own_ids is not None:
            fresh = fresh_own_ids(plan.route.key)
            if inspect.isawaitable(fresh):
                fresh = await fresh
            own.update(fresh)
        lacking = [name for name in route_ids if name not in own]
        if lacking:
            problems.append(
                f"{plan.label}: no control without A's {', '.join(lacking)} in "
                "own_ids; a request A's own ids do not get through (an invalid "
                "body, a gate on every write) is refused for B's id and a "
                "never-existing one alike"
            )
            continue
        values = {**shared, **plan.foreign, **{n: own[n] for n in route_ids}}
        response = await client_a(
            _request(
                route=plan.route,
                values=values,
                query_names=plan.url_names(),
                body=body_from(plan.body, values),
            )
        )
        if not 200 <= response.status < 300:
            problems.append(
                f"{plan.label}: A got {response.status} with its own ids "
                f"({_excerpt(response.text)}), so the refusal of B's id proves "
                "nothing; fix the body or own_ids"
            )

    return CrossWorkspaceProbeReport(
        problems=tuple(problems),
        probed=tuple(probed),
        listed=tuple(listed),
        excluded=tuple(skipped),
        unprobed=tuple(unprobed),
    )


_ID_SEPARATORS = re.compile(r"[\s/?&=#,;'\"<>()\[\]{}]+")


_URL_OR_LIST = re.compile(r"[/?=,&]")


def _id_tokens(text: str) -> set[str]:
    """``text`` and, when it is URL- or list-shaped, the parts it splits into.

    Free text stays whole: a number word in B's note is not an id B sees.
    """

    decoded = unquote(text)
    if not _URL_OR_LIST.search(decoded):
        return {decoded}
    return {decoded, *(part for part in _ID_SEPARATORS.split(decoded) if part)}


def _json_tokens(value: Any) -> set[str]:
    """Every scalar of a JSON value as text, and the parts of each string."""

    if isinstance(value, dict):
        return set().union(*(_json_tokens(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_json_tokens(item) for item in value))
    if value is None or isinstance(value, bool):
        return set()
    return _id_tokens(str(value))


def _text_tokens(text: str) -> set[str]:
    try:
        return _json_tokens(json.loads(text))
    except ValueError:
        return _id_tokens(text)


def _names_ids(field_name: str) -> bool:
    """Whether a body field's name says it holds one or more ids."""

    return field_name == "ids" or field_name.endswith(("_id", "_ids"))


def _foreign_id_name(field_name: str, foreign: Mapping[str, str]) -> str | None:
    """The ``foreign_ids`` name a body field carries, if any.

    ``thing_ids`` (a list) carries ``thing_id`` unless ``thing_ids`` itself
    is named.
    """

    if field_name in foreign:
        return field_name
    if field_name.endswith("_ids") and field_name[:-1] in foreign:
        return field_name[:-1]
    return None


def _placeholders(
    text: str,
    values: Mapping[str, str],
    varied: Iterable[str],
    normalize: Callable[[str], str],
) -> str:
    for name in varied:
        text = text.replace(str(values[name]), "<" + name + ">")
    return normalize(text)


def _excerpt(text: str, limit: int = 120) -> str:
    text = re.sub(r"\s+", " ", text)
    return text if len(text) <= limit else text[: limit - 1] + "…"
