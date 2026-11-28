# Inator backend application architecture

This document is the canonical backend boundary contract for Inator3000
applications. It standardizes dependency direction, transactions, public
errors and transport adapters while leaving business rules, SQL and external
integrations inside each application.

The executable reference is
[`examples/canonical_app`](../examples/canonical_app/README.md). The example is
tested with the package and is safer to copy than an isolated documentation
snippet.

## Goals

The architecture must make these properties obvious and testable:

- HTTP is an adapter, not the application model.
- One top-level command owns one transaction.
- Domain/application failures have stable codes without HTTP status values.
- Request and response contracts reject accidental fields by default.
- Authentication produces a small verified scalar context.
- Feature code is grouped by domain without creating reverse dependencies.
- Static boundary checks prevent route, dependency and transaction ownership
  from drifting across the documented layers.

It is not a requirement to build a repository class for every table, wrap
every SQLAlchemy expression, or eliminate efficient application-owned SQL.

## Canonical structure

New applications start with this layout. Large domains may turn a module into
a same-named package without changing the boundary.

```text
backend/
  app/
    main.py                         # composition root only
    config.py
    contracts/
      notes.py                      # request/response DTOs
    domain/
      notes.py                      # entities, value objects, pure rules
    application/
      notes.py                      # commands and queries
    ports/
      notes.py                      # repository/provider/UoW Protocols
    infrastructure/
      notes.py                      # SQLAlchemy and external adapters
    transport/
      dependencies.py              # verified context and adapter construction
      http/
        router.py                   # aggregate feature routers, no endpoints
        notes.py                    # FastAPI routes: parse -> one call
    models/                         # SQLAlchemy mapped models, app-owned
  db/
    migrations/
      versions/                    # immutable Alembic revisions
    migration_assertions.py        # app-owned domain/schema assertions
  tests/
```

For a large feature, use feature folders at the same layer:

```text
application/farm/{commands,queries}.py
contracts/farm/{requests,responses}.py
infrastructure/farm/{repository,steam_client}.py
transport/http/farm/{accounts,inventory}.py
```

Do not put `routes`, FastAPI dependencies or compatibility facades below
`application/` merely to keep a legacy import path alive.

## Dependency direction

The allowed flow is:

```text
transport/http --> application --> domain
       |                |
       |                +-------> ports
       |
       +-------> contracts

infrastructure --> ports + domain
transport/http/router.py --> transport/http feature routers
main.py -----------------> the one HTTP router aggregator + composition adapters
```

The following imports are forbidden:

- `application` or `domain` importing FastAPI, Starlette, routes or `main`;
- `application` or `domain` importing `config`, reading environment variables,
  or constructing mutable process-global settings;
- `application` importing concrete infrastructure;
- infrastructure importing route modules;
- leaf repositories/services importing compatibility route facades;
- domain objects holding `Request`, `AsyncSession`, ORM rows from unrelated
  aggregates, or transport exceptions.

`contracts` may depend on semantic Pydantic bases and validation primitives.
Domain code should prefer dataclasses/value types and remain Pydantic-free when
there is no boundary-validation benefit.

Configuration is an adapter dependency. Parse environment variables once at
the composition root, copy only bounded immutable values into an app-owned
settings dataclass, and inject that value through the application boundary. A
pure import of every `application` and `domain` module must succeed in a fresh
process with no deployment environment configured.

One named exception, in the kit: a value that only the deployment may choose,
which no application code may override, is read by the kit itself when it
builds what uses it, and is not a parameter. Today that is only
`INVITE_TTL_DAYS`, read once by `create_invites_router` through
`invite_ttl_days()` while the router is built; a bad value stops the
application then, never on a request. `invite_ttl_days()` takes `environ=` for
its own tests; a router test sets the variable.

Deployment values themselves (public origin, database URL) never have defaults
in code: the application has no deployment domain and PostgreSQL is the supported
database. See [deployment configuration](deployment-configuration.md).

## Transport adapters

Every application has one canonical HTTP namespace. Feature endpoints live
below `app/transport/http/`; `app/transport/http/router.py` only aggregates
those feature routers, and `app/main.py` includes that aggregator exactly once.
`main.py` must not import or include individual feature routers. A nested large
feature may have its own `router.py`, but it is included transitively by the
top-level aggregator:

```python
# app/transport/http/router.py
from fastapi import APIRouter

from . import notes


router = APIRouter()
router.include_router(notes.router)
```

`app/transport/dependencies.py` is the only transport dependency factory
module. It turns verified request/auth/session inputs into bounded scalar
contexts and app-owned ports; it does not define endpoints or business use
cases. It must not construct `APIRouter`, call a shared router factory such as
`create_workspaces_router()`, export a `*_router`, or decorate an endpoint.
Shared auth/workspace HTTP surfaces are ordinary feature adapters (for example
`app/transport/http/workspaces.py`) and are included by the canonical
aggregator in the same reviewed order as app-owned features.

Once an application is migrated, delete `app/routes/`, top-level `routes.py`,
`*_routes.py`, router re-export modules and direct-call compatibility facades.
Tests and background jobs import application handlers or contracts directly;
they must not keep an obsolete HTTP import path alive. There is no supported
second route namespace.

An HTTP endpoint performs only transport work:

1. FastAPI parses the path/query/body and resolves authentication.
2. Dependencies construct `OperationContext` and application-owned ports.
3. The endpoint makes one awaited command/query call and returns its result
   (`return await ...`, or the result named first and returned).

Canonical endpoint:

```python
@router.post("", response_model=NoteOut)
async def create_note(
    payload: CreateNoteIn,
    context: OperationContextDependency,
    uow: NoteUnitOfWorkDependency,
) -> NoteOut:
    return await note_commands.create_note(payload, context=context, uow=uow)
```

Routes must not execute SQL, call `commit`/`rollback`, translate integrity
errors, coordinate multiple services, or construct ad-hoc response mappings.
Transport-only concerns such as cookies, cache headers, streaming and HTTP
status selection remain in this layer.

The default `RouteAdapterPolicy` intentionally enforces the common one-call
shape. A route that must construct a `StreamingResponse`, set/delete cookies or
apply endpoint-specific cache headers should live in a clearly named transport
module scanned separately with `require_single_awaited_call=False`. The shared
scanner will still reject persistence imports/calls, dynamic imports, helpers
and wildcard imports. Test the exceptional adapter through its public behavior;
do not mirror its private AST or call sequence in a test, and do not disable the
one-call rule for the whole route tree.

Scan the complete `app/transport/http` tree, including newly added sibling
modules. The aggregator itself contains no endpoint functions, so it is
compatible with the default scanner.

## Application commands and queries

A command is a top-level mutation use case. It may:

- load aggregates through a repository or focused query port;
- enforce authorization and domain invariants;
- coordinate domain operations and provider ports;
- own a transaction through a UoW;
- return a strict response DTO or domain result.

A query is a read use case. Efficient SQLAlchemy queries are allowed directly
in an application-owned query adapter; avoid repository-per-table ceremony.
Queries still return explicit contracts and apply workspace/actor scoping.
An application that installs the kit's workspace statement scope (README,
"Workspace statement scope") gets the workspace filter on every ORM statement
as a backstop; queries still state their scope, and a deliberate
cross-workspace read says so with `include_all_workspaces`.

Leaf helpers and repositories never call `commit()` or `rollback()`. They may
`flush()` only when their documented contract requires generated values before
the top-level command commits. A flush is not a transaction boundary and its
integrity errors remain visible to the command/infrastructure adapter.

## Unit of work

Application code depends on the `UnitOfWork` protocol or an app-owned protocol
that extends it with repositories:

```python
class NoteRepository(Protocol):
    async def by_title(self, title: str) -> Note | None: ...
    async def add(self, note: Note) -> None: ...
    async def flush(self) -> None: ...
    async def reload_for_response(self, note_id: UUID) -> Note: ...


class NoteUnitOfWork(UnitOfWork, Protocol):
    notes: NoteRepository
```

`SQLAlchemyUnitOfWork(session)` is the standard adapter for an existing
request-scoped `AsyncSession`. It has these guarantees:

- the caller owns session construction and closing;
- one UoW instance is entered once;
- `commit()` completes the transaction once;
- an exception or clean exit without commit rolls back;
- SQLAlchemy exceptions are not changed into HTTP errors.

Canonical command:

```python
async with uow:
    existing = await uow.notes.by_title(payload.title)
    if existing is not None:
        raise ConflictError(
            "note.title_conflict",
            "A note with this title already exists",
        )
    await uow.notes.add(note)
    await uow.notes.flush()
    projected = await uow.notes.reload_for_response(note.id)
    response = NoteOut.model_validate(projected)
    await uow.commit()
    return response
```

Build and validate the complete response before commit. Server-managed columns
and relationships changed by the command require an explicit flush followed by
an eager refresh/re-read. This avoids sync lazy-loading (`MissingGreenlet`) and
ensures a projection failure rolls back the mutation instead of failing after
it became durable. Do not perform database-backed projection work after
`commit()`.

Do not nest independently committing UoWs inside one command. When a use case
spans multiple aggregates in the same database, expose them from one app-owned
UoW. Cross-system atomicity requires an idempotency/outbox/saga design, not a
larger database transaction disguised as a service call.

### One action over many rows

A bulk route (`POST /things:bulk`: move, mark or delete what the user picked)
is N single commands, not one big transaction. Each item goes through the
single route's own command, in its own unit of work, and its outcome is that
item's result:

```python
async def each(ids, one) -> list[BulkResultOut]:
    results = []
    for item_id in ids:
        try:
            outcome = await one(item_id)  # the single command: its own UoW, its rules
        except ApplicationError as error:
            if error.kind is ErrorKind.INTERNAL:
                raise  # not this item's: it ends the request, fail-closed
            results.append(BulkResultOut(id=item_id, outcome="failed", code=error.code, message=error.message))
        else:
            results.append(BulkResultOut(id=item_id, outcome=outcome))  # "done" | "unchanged"
    return results
```

- The rules are the single route's, checked again for each item (inside the
  lock its command takes), so a bulk action can do nothing a user could not
  do one row at a time. The request's own checks (role, the target the whole
  request names, a size cap on `ids`) run once, before any item, and refuse
  the whole request.
- What one item breaks fails that item alone (a semantic `ApplicationError`,
  not found, conflict, refused, becomes its `failed` result with the error's
  code and message; an `INTERNAL` one is re-raised); what went before stays
  committed. An unexpected failure (the database gone) ends the request, with
  the items before it committed, as N single requests would have left them.
- Answer `200` with counts (`done`, `unchanged`, `failed`) and one result per
  item, so the client can say "Moved 7; 1 could not be moved: …" and keep the
  failed ones selected. Do not answer an error status for a partial result.
- Bound the request (`ids` at most a few hundred); a client with more sends
  them in turns.
- Do not wrap the loop in an outer transaction or nest UoWs (see above): one
  failing item would roll back the others, and a lock taken for the whole list
  holds every row the request names.

#### All or nothing: one set-based change

An action the user confirms as one count ("Move the 312 things this search
finds") may instead be all or nothing: one unit of work, under the lock the
single command takes, a 409 with the count found now when it is not the count
confirmed. The same holds for picked `ids` when they are one form edit the
user confirms after a dry run ("Edit 40 things": the dry run shows each row
was → will be, the same planner applies it) and an undo puts the set back as
one change; their bound is the set-based one below, not the few hundred of
the loop, and a picked row gone since the dry run refuses the whole request
(404), as a count that no longer holds does. It is then set-based, never a
loop:

- Resolve the set once, inside the lock, and check its count before anything
  is written.
- Read the set's rows once (`SELECT … WHERE id IN (…) FOR UPDATE`), check
  the single routes' rules over the whole set, and refuse it whole, naming
  the first row refused, before any write. When the set was planned before
  the lock and is planned again inside it (the rows changed meanwhile),
  every read of that second plan bypasses the session's identity map
  (`execution_options(populate_existing=True)`, as `oidc/sql.py` does), the
  child rows (values, classes, followers) as well as the locked parents: a
  plain ORM select gives back the objects the session loaded before the
  lock, with their old values.
- Write with one statement per kind of change: one `UPDATE … WHERE id IN
  (…)` (or one by-primary-key batch when each row gets its own value), one
  `DELETE`, one multi-row `INSERT` of the history rows the single routes
  would have written row by row. Files leave storage after the commit.
- Bound the set (a few thousand: well under asyncpg's 32,767 query
  arguments when the ids are bound one by one in `IN (…)`; `id = ANY(:ids)`
  binds one array instead) and measure how long the lock is held at the
  bound, on PostgreSQL with planner statistics. Keep it well under a second.
- The single command's rules and history are written a second time here,
  so tests keep the two in step: for each refusal of the single command, a
  set holding one such row is refused whole, that row named, nothing
  written; and a row changed in the set gets the same history rows as the
  same row changed through the single route.
- Guard the cost with a test that the statements sent do not grow with the
  set (the same count for 4 rows and for 16), not with a timing assertion.

A loop of the single commands inside one transaction is what this rules out:
it sends a dozen statements per row, and every other write to the workspace
waits for all of them (measured: 19 s at 1,000 rows, 148 s at 5,000; the
set-based change holds the same lock for under half a second at 5,000).

## Locks and external I/O

Keep database locks short and deterministic:

- fetch an external quote/snapshot before acquiring row locks when possible;
- prove that no request transaction or pooled connection remains open while
  waiting on the provider; authentication and planning reads often autobegin a
  transaction even when no explicit lock was requested;
- record a fingerprint/version for rows used to calculate the mutation;
- acquire locks in a stable order;
- re-read and validate the fingerprint under the lock;
- mutate and commit;
- retry the whole command only under an explicit idempotency contract.

Do not perform unbounded network I/O while holding row locks. If an external
side effect must happen after commit, store an outbox record in the same
transaction and deliver it asynchronously. If it must happen before commit,
define compensation and idempotency behavior explicitly.

## Application errors and HTTP

Application/domain code raises semantic errors from
`inator_backend_kit.errors`:

- `InvalidInputError`
- `NotFoundError`
- `ConflictError`
- `ForbiddenError`
- `UnavailableError`
- `InsufficientStorageError`

Each instance has a stable lowercase `code`, a public `message`, optional
scalar public `params`, and a semantic `kind`. It never contains an HTTP status
or headers.

The composition root installs an explicit per-application catalog:

```python
install_application_error_handler(
    app,
    catalog={
        "note.title_conflict": application_error_http_spec(ErrorKind.CONFLICT),
    },
)
```

The canonical wire response is:

```json
{
  "detail": {
    "code": "note.title_conflict",
    "message": "A note with this title already exists",
    "params": {"title": "Roadmap"}
  }
}
```

Catalog entries may override status, detail rendering and safe headers for a
real transport requirement. An unknown code, a direct/internal
`ApplicationError`, or a failing renderer returns a generic 500. This
fail-closed behavior prevents a new internal message from becoming public by
accident. It also turns a forgotten catalog entry into a 500, so each app
keeps one `error_catalog_testing.assert_application_error_catalog_complete`
test that fails when a raised code has no entry or an entry of another kind.

App-specific codes and messages stay in the app. The kit owns semantic kinds,
validation and the FastAPI adapter, not a global fleet error catalog. A kit
helper such as `DiskSpaceGuard` may raise a default code
(`insufficient_storage`); the app still registers that code, or the
namespaced one it passes to the helper, in its own catalog, and the catalog
renders it for HTTP requests only.

The published contract should carry the same statuses. A route passes the
codes it can raise to `application_error_responses(catalog, *codes)`, which
builds its `responses=` from the catalog: one entry per status listing the
codes, with the canonical body (codes as an enum), the legacy string
`detail`, or an undescribed `detail` for a custom renderer. Codes the catalog
maps to 422 stay out, so FastAPI's own request-validation schema remains; a
code missing from the catalog raises `ValueError`.

```python
@router.post(
    "/mail/read",
    responses=application_error_responses(
        APPLICATION_ERROR_HTTP_CATALOG, ACCOUNT_NOT_FOUND, ACCOUNT_LOCKED, UPSTREAM_TIMEOUT
    ),
)
```

A route lists only its own codes there. The statuses its dependencies
refuse with (credentials, workspace, role, rate limit, body cap) are added
by `setup_inator_app`; on a status the route documents itself they join the
same entry, so `workspace_not_found` appears next to the application's own
404 code without the route naming it (README, "Refusals in the OpenAPI
document").

`ServiceError(status_code, detail, headers)` and
`install_service_error_handler()` are migration-only compatibility. They
preserve the existing `{"detail": ...}` response exactly and accept both the
Money keyword form and Steam positional form. New code must not raise
`ServiceError`.

## Pydantic boundary models

Choose the semantic base, not raw `BaseModel`:

| Base | Use | Extra fields |
| --- | --- | --- |
| `StrictRequestModel` | JSON request bodies | forbidden |
| `StrictResponseModel` | canonical computed responses | forbidden |
| `OrmResponseModel` | canonical ORM/domain projections | forbidden, `from_attributes=True` |
| `ExtensibleResponseModel` | deliberately extensible/external projections | allowed |

`StrictRequestModel` and `ExtensibleResponseModel` retain their historical
class identities; importing them through `application_models` is additive.
Use bounded validation primitives for every public string, collection, URL and
JSON document. `ExtensibleResponseModel` is an explicit exception, never the
fleet default.

## Operation context

`OperationContext` carries only verified scalar identity/scope:

- `actor_id`: integer or UUID;
- `workspace_id`: UUID;
- optional role, auth kind and request ID.

Construct it after authentication and workspace membership checks. Do not put
the raw token, `Request`, ORM user/workspace rows, secrets or a database session
inside it. An app may wrap or extend the concept with another immutable
dataclass if it needs additional verified scalar claims.

Use `create_workspace_dependency_bundle()` for the repeated JWT/domain
workspace configuration and `operation_context_from_workspace()` for the
scalar projection. The bundle deliberately does not own an HTTP router; the
application still creates its workspace feature adapter below
`transport/http/`. Before provider or streaming work, call
`close_clean_read_transaction()` after the scalar snapshot to release an
autobegun authentication/read transaction without discarding pending writes.

Background jobs use the same application handlers and a deliberately
constructed system/actor context. They do not call HTTP route functions.

A loop over a high-rate event stream decides in memory which events need the
database and opens a session only for those. Every session checkout costs a
pre-ping round trip (`pool_pre_ping=True` is the kit default), so a session per
event caps the loop at the database's round-trip rate and it falls behind the
feed.

## Architecture boundary tests

The shared static helpers turn independently documented boundaries into release
gates. They are not a way to mirror the current implementation in the test
suite. A useful architecture test should still pass after a harmless rename,
file split or private refactor that preserves the boundary.

```python
from inator_backend_kit.architecture_testing import (
    HttpCompositionPolicy,
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    assert_no_architecture_violations,
    find_http_composition_violations,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundary_violations,
)

assert_no_architecture_violations(
    find_import_boundary_violations(
        APP_ROOT / "application",
        policy=ImportBoundaryPolicy(
            package="app.application",
            forbidden_prefixes=("fastapi", "starlette", "app.transport"),
            allowed_application_prefixes=(
                "app.application",
                "app.contracts",
                "app.domain",
                "app.ports",
            ),
        ),
    )
)

assert_no_architecture_violations(
    find_route_adapter_violations(
        APP_ROOT / "transport/http",
        policy=RouteAdapterPolicy(
            package="app.transport.http",
            delegate_prefixes=("app.application",),
        ),
    )
)

assert_no_architecture_violations(
    find_http_composition_violations(
        APP_ROOT,
        policy=HttpCompositionPolicy(package="app"),
    )
)

assert_no_architecture_violations(
    find_transaction_boundary_violations(
        APP_ROOT,
        allowed_relative_globs=("infrastructure/**/uow.py",),
        allowed_function_globs=("application/**/commands.py:*",),
    )
)

assert_no_architecture_violations(
    find_import_cycle_violations(
        APP_ROOT,
        policy=ImportCyclePolicy(
            package="app",
            include_prefixes=("app.application", "app.domain", "app.ports"),
        ),
    )
)
```

Keep allowlists tied to an architecture rule: dedicated UoW adapters own the
low-level transaction implementation, while top-level mutation commands own
application transaction boundaries. Do not use a broad allowlist merely to make
a violation disappear. An entry that matches no file or function under the
root (a renamed module, a removed helper) is a `transaction-allowlist-stale`
violation, so a grant does not outlive renamed or removed code. A function
that still exists but no longer begins or commits keeps its grant: remove the
entry with the call. The transaction scanner is intentionally lexical and
fail-closed around indirect or reflective access to `begin`, `commit` and
`rollback`; it protects ownership, not the exact number, line or spelling of
private calls.

Each rule raises `ValueError` when its root is not there or holds no Python
file, and the ports rule when the package defines no Protocol: after a rename
or a typo a rule with nothing to read would otherwise pass while checking
nothing.

`find_port_type_violations("app.ports")` is the typed-ports rule, and
it is opt-in. Every public method and property of a Protocol (or an abstract
base class) under `ports/` declares its return type, and neither that type
nor a Protocol attribute contains `object`, `Any` or a generic without
parameters (`dict`, `Mapping`, `list`, `Callable`, `Awaitable`, `type`, ...),
also one level down or deeper: in a field of a contract DTO (a Pydantic
model), dataclass, TypedDict or NamedTuple it names, or as the type a
`NewType` stands for. A result whose
type variable nothing binds (not the port's own parameter, not a parameter's
type) is whatever the caller says and is reported too. A port that returns `object` or a dict lets a wrong
shape travel from infrastructure to the response unseen by the type checker,
and the handler has to re-validate what the adapter already knew. Ports
return contract DTOs or domain dataclasses instead; a recursive JSON alias
without `Any` is fine. `check_parameters=True` applies the rule to parameters
too. Unlike the lexical checks it imports the ports package, which is safe
because ports are pure Protocol modules without deployment configuration:

```python
def test_ports_name_their_types() -> None:
    assert_no_architecture_violations(find_port_type_violations("app.ports"))
```

`find_http_composition_violations()` enforces the canonical namespace,
aggregator ownership and static router composition. It rejects legacy route
namespaces, route registration in `main.py`, orphan endpoint modules, dynamic or
reflective wiring and HTTP ownership in the dependency module. The default
policy discovers the tree recursively. The optional
`expected_http_modules`/`expected_endpoint_modules` fields exist for a genuinely
published fixed extension layout; ordinary applications should not copy their
current private file list into those fields.

`find_http_endpoint_definitions()` and `find_transaction_boundaries()` remain
useful diagnostic tools (`fastapi_contract_inventory()` and
`fastapi_contract_snapshot()` are deprecated since 0.25.0 and removed in
3.0). They help explain a violation or review a deliberate public
API change. Consumer tests must not freeze their source locations, full tuples,
route/dependency counts, callable fingerprints or SHA-256 digests. Those values
are mechanically derived from the implementation and create
[change-detector tests](https://testing.googleblog.com/2015/01/testing-on-toilet-change-detector-tests.html):
they fail on harmless refactors without proving user-visible behavior.

For the same reason, do not test exact private module/function/import
inventories, AST shapes, line counts, source hashes, byte-for-byte templates or
private call order. Prefer:

- request/response and failure behavior through ASGI;
- normalized OpenAPI when it is the published client contract;
- import-direction, cycle, route-delegation and transaction-ownership rules;
- transaction commit/rollback semantics and provider-I/O concurrency behavior;
- public package exports, signed formats, provenance and security policy;
- small synthetic fixtures that verify the shared scanners themselves detect
  and explain each supported violation.

Architecture checks are a backstop, not a substitute for code review or
behavioral tests. A test should name the contract it protects, not restate how
the current code happens to implement it.

## Kit-owned versus app-owned

The backend kit owns:

- semantic error classes and FastAPI error installers;
- semantic Pydantic bases and bounded validators;
- scalar operation context;
- generic UoW protocol and SQLAlchemy session adapter;
- architecture test helpers;
- shared auth, pagination, migration and delivery primitives.

Each application owns:

- error codes/messages and their public catalog;
- request/response fields and domain objects;
- repositories, SQL, locks and transaction choreography;
- Steam/Market/Proxmox/other provider ports and adapters;
- legacy migration fixtures and domain schema assertions;
- authorization rules beyond shared authentication/workspace primitives.

If a helper mentions an app entity, table, provider or error code, it normally
belongs in that app. Promote it only after multiple consumers share the same
contract and tests, not merely similar-looking code.

### Shared feature modules

A few kit packages are whole features several applications serve the same
way: `workspaces`, `equipment` (docs/equipment.md) and `admin`. They own what the
list above gives to applications (error codes and catalog, a reference
repository and model mixin, provider ports), because the point is one
contract and one client for all of them. They follow the rest of this
document like an application would: commands own their transaction through
a unit of work, repositories never commit, an endpoint makes one awaited
service call, streaming routes live in their own module. The application
still owns its table, migration, scoping, authorization and every adapter
that reaches the outside world.

A new shared feature module is provisional until a first application runs
on it with its own tests passing: it says so in its doc and may change in a
minor release until then. Its source must be an application's working
code, not a design for one, unless the kit ships it first: then its doc
names that first application and the client release it pairs with, and it
stays provisional until the application runs it (`admin`: Thinginator with
`@inator/ui-kit` 1.58.0).

## Legacy migration

Migrations are additive and feature-by-feature:

1. Install the shared handlers/models/UoW without changing endpoints.
2. Move the app's `ServiceError` definition to a re-export of the compatibility
   class and install its exact compatibility handler.
3. Choose one feature and define strict contracts and application errors.
4. Move transaction ownership to its top-level command.
5. Make its route a one-call adapter and enable the shared boundary checks.
6. Repeat; remove compatibility facades only when no imports remain.

Existing HTTP-coupled persistence helpers such as `commit_or_409()` and
`CursorCodec.decode_or_422()` remain supported for compatibility. New
application code uses pure SQLAlchemy/UoW behavior and calls
`CursorCodec.decode()` without wrapping it: `setup_inator_app` answers a
refused cursor (`CursorError`) with 400 and one of `CURSOR_ERROR_CODES` in
`{"detail": {"code", "message"}}`. Publish that 400 in the route's contract
with `responses=cursor_error_responses(application_error_responses(...))`, or
declare `CURSOR_ERROR_RESPONSE` on the dependency that decodes the cursor with
`declare_dependency_error_responses`; either merges the cursor codes into a
400 the route already documents.

The same way, `setup_inator_app` answers 503 `database_busy` with
`Retry-After` where PostgreSQL cut a statement off or rolled its transaction
back so that a retry can succeed: `statement_timeout` or `lock_timeout`
(SQLSTATE 57014 / 55P03), a deadlock's victim (40P01) and a serialization
failure (40001). A deadlock needs no timeout, so every application that runs
on PostgreSQL can answer it: such an application publishes it with
`declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)` on its
session dependency. The kit does not list it by default, because that would
change the OpenAPI document of every application in a patch release.
