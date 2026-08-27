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
- Static ratchets prevent a refactor from drifting back into route or service
  monoliths.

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
3. The endpoint makes one awaited command/query call and returns its result.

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
and wildcard imports. Add an app-owned AST/ASGI assertion for the small set of
allowed transport statements; do not disable the one-call rule for the whole
route tree.

Scan the complete `app/transport/http` tree, including newly added sibling
modules. Keep a separate exact inventory for the intentionally statementful
cookie/streaming modules. The aggregator itself contains no endpoint functions,
so it is compatible with the default scanner.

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
accident.

App-specific codes and messages stay in the app. The kit owns semantic kinds,
validation and the FastAPI adapter, not a global fleet error catalog.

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

## Architecture ratchets

The shared static helpers make boundaries part of the test suite:

```python
from inator_backend_kit.architecture_testing import (
    HttpCompositionPolicy,
    HttpEndpointDefinition,
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    TransactionBoundary,
    assert_no_architecture_violations,
    find_http_composition_violations,
    find_http_endpoint_definitions,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundaries,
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

# The shared scanner owns the canonical grammar; the app owns exact modules.
HTTP_POLICY = HttpCompositionPolicy(
    package="app",
    expected_http_modules=(
        "__init__.py",
        "router.py",
        "widgets.py",
    ),
    expected_endpoint_modules=("widgets.py",),
    # Extend only for trusted non-HTTP router frameworks used by this app.
    non_http_router_prefixes=("aiogram",),
)
assert_no_architecture_violations(
    find_http_composition_violations(APP_ROOT, policy=HTTP_POLICY)
)
assert find_http_endpoint_definitions(APP_ROOT, policy=HTTP_POLICY) == (
    HttpEndpointDefinition(
        "transport/http/widgets.py",
        18,
        0,
        "router",
        "post",
        "create_widget",
    ),
)

# Keep the rest of transport exact too; the HTTP subtree is already frozen by
# HTTP_POLICY. Existence checks alone are fail-open.
EXPECTED_NON_HTTP_TRANSPORT_MODULES = (
    "__init__.py",
    "dependencies.py",
)
assert (
    tuple(
        path.relative_to(APP_ROOT / "transport").as_posix()
        for path in sorted((APP_ROOT / "transport").rglob("*.py"))
        if not path.is_relative_to(APP_ROOT / "transport/http")
    )
    == EXPECTED_NON_HTTP_TRANSPORT_MODULES
)

assert_no_architecture_violations(
    find_transaction_boundary_violations(
        APP_ROOT,
        allowed_relative_globs=("infrastructure/**/uow.py",),
        allowed_function_globs=(
            "application/widgets/commands.py:create_widget",
            "application/widgets/commands.py:update_widget",
        ),
    )
)

assert find_transaction_boundaries(APP_ROOT) == (
    TransactionBoundary(
        "application/widgets/commands.py",
        42,
        10,
        "create_widget",
        "uow",
        "commit",
    ),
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

Keep this allowlist exact. Grant whole-file ownership only to dedicated UoW
adapters. Application commands use ``allowed_function_globs`` in
``relative/path.py:qualified.name`` form, so query functions, leaf helpers and
repositories cannot inherit transaction ownership merely because they share a
module with a command. Class and nested-function names are dot-qualified; the
patterns support shell-style wildcards, but explicit names are preferred.

The transaction ratchet is a conservative lexical guardrail, not a Python
execution simulator. A legitimate boundary must be written directly as
`receiver.begin(...)`, `receiver.commit(...)` or `receiver.rollback(...)`,
where the receiver is a plain name/dotted attribute chain. Zero-argument
`super().commit()` and its protected siblings are also supported for UoW
subclasses. Calls are inventoried whether reachable or unreachable and whether
they occur in ordinary functions, generator bodies, async-generator bodies,
defaults, decorators or class-definition expressions. Definition expressions
belong to their enclosing lexical owner.

A protected method used as a value, callback, default, decorator, container
member or descriptor is rejected as `transaction-indirect`. Reflective access
through `getattr`, builtins/type namespaces, mappings or protected method
strings is rejected when its transaction origin is statically visible. These
violations cannot be exempted by module or function allowlists. Syntax errors
are always `source-parse` violations, including inside an allowlisted UoW file.
If a use case needs a transaction, write the direct call instead of teaching
the scanner another alias or reflection form.

For a legacy scan where a non-database client also exposes a direct method
named `commit`, `receiver_names=("db", "session", "uow")` may filter a
provably unrelated named receiver such as `source_control.commit()`. Unknown
or complex receivers remain fail-closed, and indirect access through a selected
receiver is still rejected. This filter weakens the guardrail; new applications
must keep the all-receiver default. Splitting the scan by subtree is preferred.
An empty `allowed_relative_globs` tuple means no file owns a direct boundary.

Canonical applications keep the scanner defaults: all receivers and
`begin`/`commit`/`rollback`. Function allowlisting proves ownership, not
cardinality: add an
app-owned `find_transaction_boundaries()` assertion for the exact path, line,
zero-based column, qualified caller, lexical receiver and method. Inventory
entries are frozen and deterministically ordered, and same-line calls remain
separate, so a second commit cannot hide inside an already approved command.

The import scanner resolves relative imports, aliases, constant string
concatenation, `__import__`, `importlib.import_module`, reflective `getattr`,
`eval` and `exec`, and rejects wildcard imports by default. The cycle scanner
builds an internal module graph and reports deterministic strongly connected
components; use explicit ignore prefixes only for reviewed composition or
temporary compatibility modules. Ratchets are a backstop, not a replacement
for code review; apps should also freeze route order/contracts and add
feature-specific size or dependency assertions where valuable.

`find_http_composition_violations()` is the shared source grammar for the HTTP
namespace. It recursively scans the entire app tree, requires the canonical
`transport/dependencies.py` and `transport/http/router.py`, and requires
`main.py` to import the aggregator and call
`app.include_router(<that exact import>)` once at top level. No feature router,
second aggregator or direct route registration is allowed in `main.py`.

The scanner permits the top-level aggregator to perform static router
composition only: imports, module-scope `APIRouter`/`Depends` setup and direct
top-level `local_router.include_router(...)` calls. It rejects endpoint
decorators, `add_api_route`, duplicate/nested registration, aliases, lambdas,
helpers, dynamic imports, reflection and direct `.routes` access. Nested
feature-group `router.py` modules use the same composition grammar. Every
endpoint-bearing module must be transitively reachable from the top-level
aggregator.

Feature endpoints may exist only in recursively discovered
`transport/http` feature modules, never in `router.py`, `__init__.py`,
`main.py`, dependencies or a legacy facade. The policy's exact HTTP-module and
endpoint-module inventories fail on both missing and newly added nested files;
`find_http_endpoint_definitions()` freezes each decorator's path, line, column,
router, method and function. Update these inventories deliberately whenever a
public feature is added.

The same scan rejects `routes.py`, `routes/`, `*_routes.py`, router files
outside the canonical namespace, extra `deps.py`/dependency factory facades,
legacy route imports and reflective route construction/exports. It recognizes
constant concatenation, `getattr`, mapping access, `methodcaller`,
`__import__` and `importlib.import_module` forms, so a dynamic alias is not a
supported compatibility mechanism.

Freeze the reviewed AST of `transport/dependencies.py` as well, including its
top-level statement, import/export and call shapes. A denylist of names is not
sufficient: reflective access such as `fastapi.__dict__[...]` plus a computed
`globals()[...]` export can otherwise construct and publish a router without
spelling `APIRouter` or `*_router` as one token.

Feature route modules remain composition surfaces. The shared scanner rejects
programmatic route mutation, while `RouteAdapterPolicy` validates endpoint
bodies. Applications should additionally freeze a reviewed top-level AST
inventory/shape when they need to prohibit feature-specific setup beyond the
shared grammar.

Finally, compose the real FastAPI app and freeze its ordered effective route
inventory. Record, at minimum, path/path format, methods, route and operation
identifiers, status, response class/media type, schema inclusion, tags,
deprecation, endpoint and response-model symbols. Recursively inventory the
complete `Dependant` graph—not only each route's direct children—with every
dependency's index/name path, callable fingerprint, cache flag, execution
scope, request/connection injection names, `security_scopes_param_name`,
and ordered `own_oauth_scopes` and `parent_oauth_scopes`. Recompute effective
OAuth scopes, effective dependency scope, generator-callable kind,
security-scheme status and transitive scope-use semantics from the declared
callable/dependency graph; do not snapshot FastAPI's version-specific cached
derived attributes. A callable fingerprint is more than `module.qualname`:
factory-generated auth/workspace dependencies often share that name. Include
deterministic, secret-safe normalized positional and keyword defaults plus
closure semantics. Callable instances and captured configuration objects
include their class identity and complete fixed dataclass/instance state,
including private configuration. Exclude only an exact reviewed inventory of
mutable runtime-only state such as limiter buckets, locks and counters, and
prove that invoking the dependency does not change its fingerprint. Callable
security instances additionally include public scheme configuration, such as
scheme/flow URLs, declared scopes and `auto_error`. Redact secret-bearing
defaults, closure cells and object fields by semantic field name; never place
credentials, tokens or private keys in a frozen test snapshot or fingerprint
input.

The inventory must also freeze FastAPI's compiled parameter contract for every
node in the dependency graph. Preserve the ordered path, query, header, cookie
and body `ModelField` lists, including field class, name, alias, required flag,
mode, type/annotation and secret-safe default. Normalize `FieldInfo.asdict()`
and the complete sorted `vars(field_info)` instance/subclass state so fields
such as `Path.in_`, `Header.convert_underscores`, `Body.embed`, media type,
schema flags and OpenAPI examples cannot drift and future FastAPI subclass
attributes fail closed. Unlike `dir()`, `vars()` does not execute arbitrary
properties. Never execute a default factory while inventorying it; freeze its
callable identity and secret-safe configuration instead of its time-dependent
result. Treat either a sensitive Python parameter name or sensitive public
alias as secret-bearing when normalizing defaults and examples. Large
applications may store the route/node counts and SHA-256 of the
complete deterministic ordered semantic tuple instead of a
multi-hundred-kilobyte literal, provided the serializer has direct field-level
regressions, secrets are proven absent and the digest is stable across fresh
processes. This runtime ratchet detects
duplicate aggregator inclusion, hidden programmatic routes, OAuth scope drift,
nested auth/workspace dependency drift and Header/Query/Body contract drift
even if their source spelling evades a static rule. Update both the
feature-module AST inventory and effective route inventory deliberately
whenever the public API changes.

Use `fastapi_contract_snapshot()` from
`inator_backend_kit.fastapi_contracts` for this shared baseline. Its
`FastAPIContractPolicy` can select reviewed path prefixes and declare exact
runtime-only instance attributes; do not copy the serializer into an app test.
Freeze `route_count`, `dependency_count` and `sha256`. Keep app-owned fixtures
only for additional local invariants and use the returned semantic `inventory`
to diagnose a deliberate digest change.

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

## Legacy migration

Migrations are additive and feature-by-feature:

1. Install the shared handlers/models/UoW without changing endpoints.
2. Move the app's `ServiceError` definition to a re-export of the compatibility
   class and install its exact compatibility handler.
3. Choose one feature and define strict contracts and application errors.
4. Move transaction ownership to its top-level command.
5. Make its route a one-call adapter and enable ratchets for that feature.
6. Repeat; remove compatibility facades only when no imports remain.

Existing HTTP-coupled persistence helpers such as `commit_or_409()` and
`CursorCodec.decode_or_422()` remain supported for compatibility. New
application code should use pure SQLAlchemy/UoW behavior and `CursorCodec.decode()`
with an app error at the application boundary.
