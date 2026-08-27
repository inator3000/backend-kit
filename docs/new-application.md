# Building a new Inator backend

This is the implementation checklist for a new application. Read the
[architecture contract](application-architecture.md) first, then copy from the
[tested canonical app](../examples/canonical_app/README.md).

## 1. Create the layers

Start with these packages even if each contains only one module:

```text
app/
  main.py
  config.py
  contracts/
  domain/
  application/
  ports/
  infrastructure/
  transport/dependencies.py
  transport/http/
    router.py
    widgets.py
  models/
```

Group code by feature inside each layer. Do not create a generic `helpers.py`,
`utils.py` or `core.py` dependency hub; name the capability it owns.

## 2. Pin and wire the shared kit

Pin an immutable backend-kit version through `uv.lock`. Use
`create_async_session_bundle()` for the engine/session factory,
`run_migration_entrypoint()` for self-hosted/managed migrations,
`setup_inator_app()` for health/readiness/common routers and
`inator_spa_delivery()` for the standard SPA policy.

Keep `main.py` a composition root. It may import concrete infrastructure and
FastAPI because its job is to connect adapters; use cases must not import it.
Parse environment/configuration there as well. Inject an immutable app-owned
settings value into use cases; importing `application` must never require
`DATABASE_URL`, API credentials, filesystem roots, or another deployment env.

## 3. Define strict contracts

Use semantic bases and bounded fields:

```python
class CreateWidgetIn(StrictRequestModel):
    name: Annotated[str, bounded_string(min_length=1, max_length=128)]


class WidgetOut(OrmResponseModel):
    id: UUID
    workspace_id: UUID
    name: str
```

Use `StrictResponseModel` for computed DTOs and `OrmResponseModel` for
attribute projection. Use `ExtensibleResponseModel` only when extra fields are
an intentional part of the public contract. Never use raw `BaseModel` as a
shortcut at an API boundary.

## 4. Define domain objects and ports

Domain objects contain rules and values without FastAPI or database sessions.
Ports describe only what a use case needs:

```python
class WidgetRepository(Protocol):
    async def by_name(self, name: str) -> Widget | None: ...
    async def add(self, widget: Widget) -> None: ...
    async def flush(self) -> None: ...
    async def reload_for_response(self, widget_id: UUID) -> Widget: ...


class WidgetUnitOfWork(UnitOfWork, Protocol):
    widgets: WidgetRepository
```

Prefer focused repository/provider interfaces over generic CRUD bases. A
complex read endpoint may use a dedicated query port returning its response
projection directly.

## 5. Implement infrastructure adapters

Place SQLAlchemy repositories, provider clients and the app-owned UoW in
`infrastructure/`. Repositories apply workspace scope to every lookup and do
not commit. Map unique/check/foreign-key failures to application errors at the
narrowest layer that understands their meaning; do not leak driver messages.

Construct `SQLAlchemyUnitOfWork` with the request-scoped session when the
generic adapter is sufficient. If the app UoW exposes repositories, wrap or
subclass by composition and keep the same lifecycle contract.

## 6. Write one top-level handler

A mutation handler owns the complete transaction:

```python
async def create_widget(payload, *, context, uow) -> WidgetOut:
    async with uow:
        if await uow.widgets.by_name(payload.name) is not None:
            raise ConflictError(
                "widget.name_conflict",
                "A widget with this name already exists",
            )
        widget = Widget(...)
        await uow.widgets.add(widget)
        await uow.widgets.flush()
        projected = await uow.widgets.reload_for_response(widget.id)
        response = WidgetOut.model_validate(projected)
        await uow.commit()
        return response
```

Only top-level commands commit or roll back. Keep provider calls outside row
locks where possible and use a fingerprint/revalidation step for data used
before locking.

Validate the response before the commit. If a mutation changes a relationship
or a server-managed column, explicitly flush and eager re-read the whole
response graph first. A test must prove that projection failure rolls back and
that no async lazy load (`MissingGreenlet`) is required.

Authentication and planning queries may already have autobegun a transaction.
Before a slow provider call, assert the session contains no pending mutations,
close that read transaction, copy a scalar fingerprint, perform I/O with no
connection or row lock held, then lock and revalidate before applying the
result. Use `close_clean_read_transaction()` for this boundary and
`SQLAlchemyUnitOfWorkFactory` when a port bundle needs a fresh UoW around the
existing request session.

## 7. Build verified dependencies

Authentication/workspace dependencies construct `OperationContext` after
verification. UoW/repository dependencies construct adapters around the
request-scoped session. Put these factories in `transport/dependencies.py`,
not in a route module and not in `application/`.

Use `create_workspace_dependency_bundle()` to build the shared JWT/domain
workspace dependencies without transferring router ownership to the kit, and
`operation_context_from_workspace()` to snapshot the verified scalar context.

The context contains scalar IDs/claims only. Never pass `Request`, raw tokens,
secrets or ORM identity rows into application handlers.

## 8. Add one-call routes

Route modules define routers and endpoints, not helper/service logic:

```python
@router.post("", response_model=WidgetOut)
async def create_widget(
    payload: CreateWidgetIn,
    context: OperationContextDependency,
    uow: WidgetUnitOfWorkDependency,
) -> WidgetOut:
    return await widget_commands.create_widget(payload, context=context, uow=uow)
```

Cookies, streaming and cache headers are legitimate transport concerns. SQL,
transactions, locks and provider choreography are not.

Aggregate feature routers in exactly one module:

```python
# app/transport/http/router.py
from fastapi import APIRouter

from . import widgets


router = APIRouter()
router.include_router(widgets.router)
```

`app/main.py` imports this `router` (normally as `api_router`) and calls
`app.include_router(api_router)` exactly once. It never imports feature route
modules directly. Do not create `app/routes/`, top-level `routes.py`,
`*_routes.py` or router re-export facades; tests call the application layer
directly when they do not need an ASGI boundary.

`transport/dependencies.py` constructs verified contexts and concrete adapters
only. It contains no `APIRouter`, `create_workspaces_router()` (or another
shared router factory), endpoint decorators or `*_router` exports. Put shared
workspace/auth HTTP routers in a feature module such as
`transport/http/workspaces.py` and include them through `router.py`.

Scan ordinary routes with the default one-call policy. Scan the exceptional
cookie/streaming module separately with `require_single_awaited_call=False`
and add a focused app-owned assertion for its bounded transport statements;
never weaken the entire route directory for one endpoint.

## 9. Register the public error catalog

Choose stable namespaced codes and register every public code explicitly:

```python
ERROR_CATALOG = {
    "widget.name_conflict": application_error_http_spec(ErrorKind.CONFLICT),
    "widget.not_found": application_error_http_spec(ErrorKind.NOT_FOUND),
}

install_application_error_handler(app, catalog=ERROR_CATALOG)
```

Treat code, status, detail shape and safe headers as API contract. Add an ASGI
test for each distinct rendering rule. Unknown codes intentionally return a
generic 500.

## 10. Add migrations and release fixtures

Create Alembic revisions with reversible upgrade/downgrade behavior where the
data model permits it. Add app-owned validators for:

- fresh database upgrade;
- legacy supported revision/data fixture;
- previous-head upgrade;
- retry/idempotency behavior;
- rollback marker or explicit irreversible policy.

Self-hosted `docker compose pull && docker compose up -d` keeps auto-migration
enabled. Managed CI runs the same migration implementation once, then starts
the app with `AUTO_MIGRATE=0`.

## 11. Generate and test the API contract

Generate OpenAPI from the composed app and treat it as a versioned contract.
Generate the frontend client from that schema; do not hand-maintain a second
set of request/response interfaces. Include response models on every endpoint
and test validation for extra fields, maximum sizes and invalid identifiers.

## 12. Install architecture ratchets

At minimum, tests must call:

- `find_import_boundary_violations()` for `application/` and `domain/`;
- `find_import_cycle_violations()` for internal application/domain/port cycles;
- `find_route_adapter_violations()` for route modules;
- `find_http_composition_violations()` with exact recursive HTTP-module and
  endpoint-module inventories;
- `find_http_endpoint_definitions()` with an exact source-addressable endpoint
  inventory;
- `find_transaction_boundary_violations()` with dedicated UoW modules and
  exact ``path.py:command_function`` owners allowed;
- `find_transaction_boundaries()` with an exact frozen inventory of every
  allowed path, line, column, qualified caller, receiver and method;
- `assert_no_architecture_violations()` on every result.

Install `HttpCompositionPolicy(package="app", ...)` at the app root. Supply
exact `expected_http_modules` and `expected_endpoint_modules`, both relative to
`transport/http`, then pass `find_http_composition_violations()` to
`assert_no_architecture_violations()`. Also freeze the exact tuple returned by
`find_http_endpoint_definitions()`; it includes every nested feature
decorator's source path, line, column, router, method and function.

The shared ratchet requires `transport/dependencies.py` and
`transport/http/router.py`, recursively scans the entire app tree, asserts
that `main.py` includes only the imported canonical aggregator, and rejects
`routes.py`, `routes/`, `*_routes.py`, router files outside `transport/http`,
extra `deps.py`/dependency factory facades and imports of those obsolete
namespaces.

Router and route-method classification follows constructor and import lineage,
not method names alone. The default policy recognizes exact FastAPI
`FastAPI`/`APIRouter`/`APIRoute` origins while excluding routers proven to come
from `aiogram`. Add other trusted non-HTTP framework roots with
`non_http_router_prefixes=("aiogram", "eventbus")`; unresolved FastAPI-shaped
constructors and router-mutation owners remain fail-closed.

Make both inventories exact and recursive; a pair of `Path.exists()` checks is
not a ratchet. The shared AST grammar allows the aggregator only static router
composition: imports, module-scope `APIRouter`/`Depends` setup and direct
top-level `local_router.include_router(...)` calls. `main.py` may have one
canonical aggregator import and one exact top-level
`app.include_router(<that import>)` call. The scanner rejects absolute/dynamic
feature imports from `main`, aliases, nested/reflected registration,
`add_api_route`, direct `.routes` access, lambdas/endpoints in aggregators,
orphan endpoint modules, nested legacy route files and HTTP ownership in the
dependency module. Keep app-owned adversarial fixtures for any additional
local composition grammar.

Freeze the reviewed AST of `transport/dependencies.py` too when the app needs
an exact dependency-factory surface. The shared baseline already rejects
`APIRouter`, router factories/exports and endpoint decorators there, including
reflective construction through `fastapi.__dict__` and computed exports
through `globals()`.

Freeze the reviewed top-level AST inventory/shape of feature modules when a
feature needs a stricter local grammar. The shared composition scanner rejects
an extra module-level `router.add_api_route(...)`; the one-call scanner checks
endpoint bodies. From the composed FastAPI app, also freeze the
ordered effective routes: path and methods, route/operation identifiers,
status, response class/media type, schema flags/tags, endpoint and response
model. Recursively serialize the complete dependency graph with each
dependency's index/name path, callable fingerprint, cache flag, execution
scope, injection parameter names and ordered own/parent OAuth scopes.
Recompute effective OAuth scopes, effective dependency scope,
generator-callable kind, security-scheme status and transitive scope-use
semantics from the declared callable/dependency graph; do not snapshot
FastAPI's version-specific cached derived attributes. Direct children alone do not detect nested
auth/workspace drift. Fingerprint factory-generated callables with their module/qualname plus
secret-safe normalized defaults, keyword defaults and closure semantics.
Fingerprint callable security objects with their class and public scheme
configuration. Other callable instances and captured configuration objects
must include complete fixed dataclass/instance state, including private
configuration; exclude only an exact reviewed set of mutable runtime buckets,
locks and counters, then prove actual dependency use leaves the fingerprint
unchanged. Redact secret-bearing cells, defaults and object fields before
hashing; snapshots must never contain tokens, credentials or private keys.

For every node, freeze the ordered path/query/header/cookie/body `ModelField`
lists with field class, name, alias, required flag, mode, type/annotation and
secret-safe default. Normalize `FieldInfo.asdict()` plus complete sorted
`vars(field_info)` state; this catches `Path.in_`, Header/Body options, OpenAPI
properties and future subclass attributes without executing arbitrary
properties. Never call a default factory merely to inventory its current
result; freeze factory identity and secret-safe configuration. Secret
normalization must consider both the Python parameter name and its public
alias. For a large graph, an exact route/node count plus SHA-256 of the
complete deterministic tuple is acceptable when the serializer itself has direct regressions,
contains no secrets and produces the same digest in fresh processes. Add
explicit failing fixtures for including the aggregator twice, appending a
hidden feature route, swapping same-named factory closures, mutating captured
object configuration, changing same-class security configuration, changing
declared `own_oauth_scopes` or `parent_oauth_scopes` order, changing nested
scope propagation or a nested dependency while its direct parent remains
unchanged, `Path.in_` drift, and direct-default plus `Annotated`
Header, Query and Body contract-only drift. Prove separately that secret
defaults are redacted before snapshotting and hashing, default factories are
never called, and real limiter/dependency use does not change the digest.

Build this baseline with `fastapi_contract_snapshot()` and a narrowly scoped
`FastAPIContractPolicy` from `inator_backend_kit.fastapi_contracts`; applications
freeze its route count, dependency count and SHA-256 instead of maintaining a
private serializer. Add app-owned adversarial fixtures only for stricter local
composition or reviewed runtime-state exclusions.

Also test adversarial examples (aliased/dynamic imports and parameter
shadowing) so a ratchet cannot be bypassed by a mechanical refactor. The
shared scanners already recognize common reflective import forms.

Do not narrow the transaction scanner's default methods or receiver names in a
new app. Freeze the exact `TransactionBoundary` inventory: an allowlisted
function containing two commits is still wrong even when both calls share one
source line and legitimate owner. Scan the entire transport tree so a newly
added sibling route cannot evade the policy.

Write transaction boundaries only as direct
`receiver.begin/commit/rollback(...)` calls (or zero-argument
`super().commit()` in a UoW subclass). The scanner is deliberately lexical: it
inventories every direct call regardless of reachability or generator
suspension. It rejects a protected method used indirectly as an alias,
bound-method value, container/default/decorator value or reflective target as
`transaction-indirect`. Neither an owner allowlist nor a module allowlist
exempts indirect access or source parse errors.

Run pure-import checks for `application`, `domain`, `ports`, contracts and the
shared architecture-test module in a fresh subprocess with deployment env
removed. Scan the full internal app graph for cycles; do not omit composition
modules merely because the current graph is acyclic.

## 13. Security and observability

Before release, verify:

- bounded request fields and pagination;
- workspace scope on every direct ID lookup;
- secrets are redacted before subprocess/provider stdout enters logs;
- no authentication secrets, refresh tokens or provider shared secrets are
  present in exception details;
- timeouts and response-size limits on outbound HTTP/process calls;
- proxy-aware auth rate limiting is configured correctly;
- final-image vulnerability scanning is blocking under the fleet policy.

Log stable error codes and request IDs, not raw secrets or unbounded provider
payloads. Application errors are safe client messages, not a place for driver
or subprocess stderr.

## 14. Definition of done

A new app is ready when:

- dependency direction and transaction ratchets are green;
- routes are one-call adapters;
- every public body/response uses a semantic model base;
- every expected failure has an explicit catalog entry and ASGI test;
- commands own commits, repositories own no commits;
- every command flushes/eagerly projects before its one commit, and a
  projection failure rolls back;
- provider concurrency gates prove no transaction/lock is held while I/O is
  paused, stale results cannot overwrite newer state, and concurrent missing
  rows converge to one persisted row;
- OpenAPI and generated client are reproducible from a clean clone;
- unit, ASGI, migration and deep-smoke tests are green;
- release image is digest-pinned, signed/scanned and exposes health, ready and
  version endpoints;
- self-hosted auto-migrate and managed one-shot migration use the same code.

When uncertain, begin with the canonical example and add app-owned concepts
one at a time. Do not promote domain behavior into backend-kit merely to make
the new app tree smaller.
