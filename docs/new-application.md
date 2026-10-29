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
`setup_inator_app()` for health/readiness/common routers,
`inator_spa_delivery()` for the standard SPA policy. `setup_inator_app()`
caps request bodies at 1 MiB; put `@request_body_limit(...)` on each upload
endpoint that needs more (see the README). An
application that writes files also wires a `DiskSpaceGuard` (step 5).

Keep `main.py` a composition root. It may import concrete infrastructure and
FastAPI because its job is to connect adapters; use cases must not import it.
Parse environment/configuration there as well. Inject an immutable app-owned
settings value into use cases; importing `application` must never require
`DATABASE_URL`, API credentials, filesystem roots, or another deployment env.

Deployment values are required environment variables, not code defaults:
`DATABASE_URL` points at PostgreSQL, and the public origin comes from
`BROWSER_SESSION_PUBLIC_ORIGIN`. Do not put any deployment domain in the
repository. See [deployment configuration](deployment-configuration.md).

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

### File-backed stores

A store that writes files (uploads, replay chunks) is an infrastructure
adapter behind a port, and it must refuse cleanly when the disk is nearly
full instead of dying with `ENOSPC`. Wire the kit's guard in three places:

1. **Composition root.** Read the reserve and build one guard per store
   directory; inject the guard into the adapter like any other dependency:

   ```python
   reserve = disk_reserve_bytes_from_env()  # DISK_RESERVE_BYTES, 512 MiB default
   document_guard = DiskSpaceGuard(settings.documents_dir, reserve)
   ```

2. **The adapter.** Call `guard.check()` immediately before each write. It
   raises `InsufficientStorageError`; the adapter does not catch it, and the
   application handler lets it propagate like any other application error.
   Do not call it at startup: the process starts regardless of free space.
   The catalog only renders the 507 for writes made while handling an HTTP
   request. A writer on a WebSocket, in a background task or in a recorder
   fed by a socket catches `InsufficientStorageError` itself and turns it
   into its own transport signal, such as a dedicated close code the client
   treats as back-off rather than reconnect; a generic `except Exception`
   around that write recreates the retry loop the guard exists to stop.
3. **Catalog and readiness.** Register the code with
   `ErrorKind.INSUFFICIENT_STORAGE` (HTTP 507) and add the guard's readiness
   contributor, so `/api/ready` answers 503 with a reason while the store is
   below the reserve and a deploy fails its smoke:

   ```python
   ERROR_CATALOG = {
       # ...
       INSUFFICIENT_STORAGE: application_error_http_spec(
           ErrorKind.INSUFFICIENT_STORAGE
       ),
   }
   setup_inator_app(app, ..., readiness_checks=(document_guard.readiness_check,))
   ```

Test the adapter with `statvfs=` a fake that returns `f_bavail`/`f_frsize`
rather than by patching `os`, and add one ASGI test per store that proves the
507 envelope and the 503 readiness body below the reserve.

An application that keeps uploads on disk uses the kit's `DiskFileStore`
rather than its own (README «File storage and photos»), and three pieces
around it: downloads open the file (`store.open()`) and stream it with
`file_responses.stored_file_response()` and a `FileCache` policy instead of
`read()`ing it whole; an upload writes its bytes and commits its row with
`write_then_commit(..., committed=CommitCheck(...))` (a batch of files in one
transaction: `write_all_then_commit`), so a failed commit
removes the bytes only when it is known not to have applied; and a short
`scripts/files_reconcile.py` hands its rows to `file_reconcile.reconcile_cli`,
documented next to the backups as a manual operator check. `.env.example`
lists `DISK_RESERVE_BYTES`; see
[deployment configuration](deployment-configuration.md).

### Machine-agent credentials

An application whose devices or servers call it with a bearer credential of
their own (a device agent, a farm agent, a collector) does not write the
credential rules again. Build one `AgentCredentialPolicy` at the composition
root (prefix, hash domain, `pepper_from_env(...)`, lifetime rules, whether
authentication stamps `last_used_at`) and hand `AgentCredentials(policy)` to
the commands that issue and revoke and to the transport dependency that
authenticates. The application owns the credential table and one repository
with a single `by_hash(token_hash)` lookup that joins the subject on its id
and workspace and applies its liveness predicate (no workspace is known before
the lookup, so under the workspace statement scope it carries
`INCLUDE_ALL_WORKSPACES_OPTION`); the kit decides expired and revoked, and
never commits. Membership checks on the issuing user stay in the app's
dependency after `authenticate`. The stored hash is `hash_secret` under
the app's domain and pepper, so a table written before adoption keeps
verifying. The README's "Agent credentials" section has the full contract.

Do not use it for user API tokens (`create_tokens_router`, bare SHA-256, hard
delete) or browser sessions: those have their own stored formats.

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
generic 500, so a forgotten entry looks like a server fault. One suite test
keeps the catalog complete:

```python
from inator_backend_kit.error_catalog_testing import (
    assert_application_error_catalog_complete,
)

def test_every_raised_application_error_has_an_http_answer() -> None:
    assert_application_error_catalog_complete("app", ERROR_CATALOG)
```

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

## 12. Install architecture boundary checks

Architecture tests protect rules that are specified independently of the
current implementation. At minimum, run:

- `find_import_boundary_violations()` for `application/` and `domain/`;
- `find_import_cycle_violations()` for internal application/domain/port cycles;
- `find_route_adapter_violations()` for the complete route tree;
- `find_http_composition_violations()` with
  `HttpCompositionPolicy(package="app")`;
- `find_transaction_boundary_violations()` with dedicated UoW adapters and
  top-level mutation-command ownership;
- `assert_no_architecture_violations()` on every result.

The HTTP composition scanner requires `transport/dependencies.py` and
`transport/http/router.py`, recursively discovers feature modules, and rejects
legacy route namespaces, dynamic/reflected registration, orphan endpoints,
route ownership in `main.py` and HTTP ownership in the dependency module. Add a
trusted `non_http_router_prefixes` entry only for an actual non-FastAPI router
framework used by the application.

The transaction scanner protects ownership of `begin`, `commit` and
`rollback`. Keep its default methods and receiver coverage. Allow dedicated UoW
modules and the mutation-command namespace that the architecture document says
owns a transaction; do not freeze the exact number, source line, column or
private call order. Behavior tests must separately prove one successful commit,
rollback on failure, projection before commit and no open transaction or lock
across external I/O.

Do not make the test suite a second copy of the source tree. In particular, do
not assert exact private module/function/import inventories, AST shapes, LOC
caps, source hashes, byte-identical templates, endpoint source coordinates or
private step order. These are
[change-detector tests](https://testing.googleblog.com/2015/01/testing-on-toilet-change-detector-tests.html):
they fail after harmless refactors without showing that user-visible behavior
changed.

Likewise, do not freeze the real application's recursive FastAPI dependency
count, callable identities or inventory digest.
`find_http_endpoint_definitions()` and `find_transaction_boundaries()` are
diagnostic interfaces (`fastapi_contract_inventory()` and
`fastapi_contract_snapshot()` are deprecated since 0.25.0 and removed in
0.26.0) for explaining a violation or reviewing a deliberate contract
change. Their own package tests use small synthetic apps to prove traversal,
redaction and serialization behavior. Consumer apps should test:

- requests, responses, authorization and errors through ASGI;
- normalized OpenAPI when it is the published client contract;
- generated-client reproducibility;
- independently documented import, composition and transaction boundaries;
- public package exports, signed formats and security policy.

Run pure-import checks for `application`, `domain`, `ports` and contracts in a
fresh subprocess with deployment environment removed. Scan the full internal
app graph and transport tree so a newly added sibling cannot evade a boundary
rule. A test should state the contract it protects and remain green after a
private file split or rename that preserves that contract.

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

- dependency direction and transaction boundary checks are green;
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
