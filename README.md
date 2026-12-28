# inator-backend-kit

Shared FastAPI building blocks for the Inator3000 family.

Requires Python 3.14 or newer.

For application code, start with the normative
[architecture contract](docs/application-architecture.md), the
[deployment configuration contract](docs/deployment-configuration.md), the
[new-application guide](docs/new-application.md) and the
[tested canonical app](examples/canonical_app/README.md).

## Install

The kit is published on PyPI as
[`inator-backend-kit`](https://pypi.org/project/inator-backend-kit/), from the
source at [github.com/inator3000/backend-kit](https://github.com/inator3000/backend-kit).
No index setting or token is needed:

```bash
uv add inator-backend-kit
# or
pip install inator-backend-kit
```

Optional parts come as extras: `secrets` (encrypted columns and secret
storage), `photos` (photo processing and upload routes), `push` (Web Push),
`ntfy` (the ntfy notification channel), `oidc` (OpenID Connect sign-in) and
`testing` (the test engines and ASGI client for an application's tests), e.g.
`uv add "inator-backend-kit[photos,push]"`.

Releases up to 2.30.2 are on the maintainers' own index only; the first one
on PyPI is 2.30.3 (PyPI also holds an empty `0.0.0` placeholder that reserved
the name). Pin the version you take, e.g.
`uv add "inator-backend-kit==<version>"`, and commit `uv.lock`, so local, CI
and production use the same reviewed release.

Every release on PyPI is built and published by the repository's GitHub
Actions workflow through PyPI trusted publishing, with the digital attestations
PyPI shows on each file.

## Quick wiring

```python
# backend/app.py
from fastapi import FastAPI
from inator_backend_kit import (
    security_config_from_env,
    create_auth_router,
    make_get_current_user,
    make_version_router,
    ensure_first_invite,
    StrictRequestModel,
)
from db.models import User, InviteCode
from db.session import async_session  # your project's sessionmaker

SEC = security_config_from_env()


async def get_db():
    async with async_session() as s:
        yield s


get_current_user = make_get_current_user(User, get_db, SEC)


class UpdateMeIn(StrictRequestModel):
    avatar_url: str | None = None
    locale: str | None = None
    email: str | None = None


def user_out(u: User) -> dict:
    return {
        "id": u.id,
        "username": u.username,
        "email": u.email,
        "avatar_url": u.avatar_url,
        "locale": u.locale,
        "is_admin": u.is_admin,
    }


def apply_update(u: User, payload: UpdateMeIn) -> None:
    if payload.avatar_url is not None:
        u.avatar_url = payload.avatar_url
    if payload.locale is not None:
        u.locale = payload.locale
    if payload.email is not None:
        u.email = payload.email


app = FastAPI()
app.include_router(make_version_router())
app.include_router(
    create_auth_router(
        AuthConfig(
            user_model=User,
            get_db=get_db,
            get_current_user=get_current_user,
            security=SEC,
            user_out_fn=user_out,
            update_me_schema=UpdateMeIn,
            apply_update_fn=apply_update,
            invite_model=InviteCode,
        )
    )
)


@app.on_event("startup")
async def _seed_invite():
    async with async_session() as s:
        await ensure_first_invite(s, InviteCode)
```

The bootstrap invite is deprecated: a new application passes
`bootstrap=bootstrap_from_env()` and registers its first account with
`BOOTSTRAP_CODE` (see [First account, instance settings and the admin
API](#first-account-instance-settings-and-the-admin-api)). For the others:
the bootstrap invite expires after 7 days (`expires_in=`, or
`setup_inator_app(..., bootstrap_invite_expires_in=)`; `"never"` keeps it
until used) and its code is not printed or logged. This seed is the one
exception to `INVITE_TTL_DAYS` (see [Invites](#invites)): it keeps its own
lifetime, `"never"` included, until the deprecated seed itself goes. The operator prints it
from the database, in the app container, with the interpreter that runs the
app (the startup log line names it; in the fleet's images the venv one, as
`docker compose exec` skips the entrypoint and a bare `python` there lacks
the kit):

```bash
docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.bootstrap_invite
```

The code is printed alone on stdout and its expiry on stderr; it reads
`DATABASE_URL` and the `invite_codes` table (`--database-url`, `--table` for
other names). Exit 1 means no bootstrap invite can be redeemed. While no
invite has ever been redeemed, the next start seeds a fresh one when the last
expired or was revoked; once any invite was redeemed, none is seeded again.

That's the whole auth surface. Project code only declares its
`User`/`InviteCode` SQLAlchemy classes and the small `UpdateMeIn`
schema; everything else lives here.

`security_config_from_env()` requires a `JWT_SECRET` of at least 32 bytes
(`openssl rand -hex 32`; a shorter one refuses to start, since an HS256
secret that short can be brute-forced from any token) and reads three optional
variables: `JWT_ACCESS_TTL_MIN` (access-token lifetime in minutes, default 10),
`JWT_REFRESH_TTL_DAYS` (default 30) and `JWT_ALGORITHM` (default `HS256`).
Before 0.2.8 access tokens lived 60 minutes by default. A deployment that sets
`JWT_ACCESS_TTL_MIN` keeps its own value, so an `.env` that still says
`JWT_ACCESS_TTL_MIN=60` must drop that line to get the shorter default.

### Request-body limits

FastAPI reads and parses a request body before any dependency runs,
authentication included. Without a cap, an anonymous client can make the
process buffer an arbitrarily large body before its 401. `setup_inator_app`
caps every body at the ASGI boundary, 1 MiB with a 30 s idle timeout unless
told otherwise:

```python
from inator_backend_kit import RequestBodyLimits, request_body_limit
from inator_backend_kit.request_body_limits import MiB

setup_inator_app(
    app,
    # ...
    # The default; pass another policy, or None to install no cap.
    request_body_limits=RequestBodyLimits(),
)


@router.post("/accounts/bulk-import")
@request_body_limit(64 * MiB)
async def bulk_import(mafiles: UploadFile, ...): ...
```

`RequestBodyLimitMiddleware` is a pure ASGI middleware that wraps `receive`.
No Starlette or multipart internals are patched.

- **Cap.** It is decided on the first body read. By then the router has
  chosen the endpoint (`scope["endpoint"]`), but nothing has been read from the
  client and no dependency has run. A marked endpoint gets its own cap, which
  may be larger or smaller than `default_max_bytes`. Everything else gets
  `default_max_bytes`, including a body read by middleware before routing.
  The marker works on routes in included routers and mounted FastAPI
  applications. It must decorate the endpoint function itself.
- **Declared size.** A `Content-Length` above the cap is refused with 413
  before any byte is read. A malformed, negative or conflicting
  `Content-Length` is refused with 400.
- **Streamed size.** Otherwise the bytes are counted as they arrive, and a
  chunked body is refused with 413 once it passes the cap. For multipart, the
  cap is the whole encoded body: every part, boundary and header. Starlette's
  own per-part limits still apply on top.
- **Timeouts.** `idle_timeout_seconds` (default 30) bounds each wait for the
  next chunk. `min_bytes_per_second` (default 4096, 32 kbit/s) bounds the
  whole body read by its size: the idle timeout plus the declared
  `Content-Length` (else the route's cap) at that rate, so a 1 MiB cap gets
  286 s and a route that raises its cap gets the time to receive it, while a
  body dripped just inside the idle timeout, or at the pace of the handler's
  own work per chunk, still ends. It is measured from the handler's first
  read (`body_read_seconds(size)`), so work before that read is not charged;
  a route that is slow per chunk raises its cap or passes `None`.
  `total_timeout_seconds` (default off) is a fixed bound on top, measured
  from the start of the request, so it also counts the handler's own work.
  A spent bound still gets one receive that does not wait, which reads what
  the server has already buffered (up to its flow-control window, 64 KiB in
  uvicorn); a larger body still in the socket is refused. An empty end of
  the body sent as a message of its own (as `asgi_client` does) is read
  as well, so tests see the answer a server gives.
  A stalled or too slow body is refused with 408. None applies once the body
  is complete, so slow handlers and streaming responses are unaffected. Pass
  `None` to disable one.
- **All bodies together.** A cap per body does not bound the process: a
  hundred bodies at the cap arrive as easily as one, and 1 MiB of `{},{},{}`
  parses into some 25 MB before any dependency has asked who is sending it.
  Two budgets cover that. `max_held_bytes` (default 128 MiB) bounds the bytes
  all requests hold, from their arrival to the end of the request.
  `max_parsed_bytes` (default 128 MiB) bounds what the JSON bodies being
  handled are parsed into, estimated from the bytes that really arrived (their
  size and their number of values), not from `Content-Length`. A body that
  finds no room waits, first come first served, up to `wait_seconds` (default
  30), and is then refused with 503 `request_capacity_busy` and `Retry-After`.
  A client that leaves, or a request that is cancelled, gives its share back.
  - The first 64 KiB of a body and JSON that parses into less than 256 KiB
    (some 60 KB of text, or 2,000 short values) are not counted: a sign-in
    never waits for an import.
  - While a body waits for room, one that holds some has to keep arriving at
    64 KiB/s, with pauses of up to 5 s; otherwise it is refused with 408. So
    clients that send half a body and stop cannot keep the others out.
  - A body reserves room for its declared length at once when it passes 64 KiB,
    and one without a declared length for its route's cap; the reservation
    follows what really arrives.
  - A body larger than a whole budget is let through alone. That one body is
    then the only bound, so keep a route's own cap near what it needs.
  - A route that writes a large body to disk as it arrives reads it with
    `stream_request_body(request)` (below). It then counts with what the route
    keeps in memory, not with its size.
  - `multipart/form-data` counts toward the bytes only; Starlette reads it
    piece by piece. A route that calls `request.json()` itself should refuse
    other content types first.
  - The budgets count the body, not the errors a validator makes of it. An
    unbounded `list[...]` in a request model still turns 1 MiB of `1,1,1` into
    half a million errors, several hundred MB: bound every list
    (`bounded_collection`).
  Pass `None` to disable one.
- **Unread bodies.** Endpoints that never read the body are not affected.

Refusals use the kit's error shape and close the connection
(`Connection: close`), because the rest of the body is left unread:

```json
{"detail": {"code": "request_body_too_large",
            "message": "Request body is too large",
            "params": {"max_bytes": 1048576}}}
```

The 408 code is `request_body_timeout`, the 503 code `request_capacity_busy`
and the 400 code `invalid_content_length`. A refusal raised during a read is a
`RequestBodyRejected` (`HTTPException`) and goes through the application's
`HTTPException` handler; a malformed `Content-Length` is answered by the
middleware itself.

`setup_inator_app` installs the middleware inside CORS and delivery
hardening, so refusals carry those headers. When calling
`install_request_body_limits(app, limits)` directly, install it before any
other middleware that reads the body: middleware added later runs first and
would read the body uncapped.

The limits are on by default since 0.6.0; before that they were opt-in. Mark
every endpoint that takes a body above 1 MiB with `@request_body_limit(...)`.
`request_body_limits=None` installs no cap at all, for an application that
runs its own admission layer (healthinator's per-media-type admission).
Keep a body cap on the public reverse proxy as well (`client_max_body_size`)
at or above the largest route cap.

A route that parses its own multipart form (a file upload with text fields
beside it) reads it with `read_multipart_form`. Catching Starlette's
`HTTPException` around `request.form()` to answer a malformed form also
catches `RequestBodyRejected`, its subclass, and turns the 413 into that
answer; the reader lets the 413/408 through and calls the route's own error
only for a form that really is broken. Parsing needs `python-multipart`: the
`photos` extra brings it; an application without that extra declares it as its
own dependency.

```python
from inator_backend_kit import read_multipart_form


@router.post("/photos")
@request_body_limit(16 * MiB)
async def upload_photo(request: Request, ...):
    form = await read_multipart_form(
        request,
        malformed=errors.file_missing,        # broken form, or over the limits below
        not_multipart=errors.not_multipart,   # optional; defaults to `malformed`
        max_files=1,
        max_fields=8,
        max_part_size=64 * 1024,              # text fields; files are not limited by it
    )
    try:
        ...
    finally:
        await form.close()
```

A route that takes a large file as its raw body and writes it to disk as it
arrives reads it with `stream_request_body`. With `request.stream()` the body
counts with its whole size, because the kit cannot see what becomes of it, so
while a 1 GiB import arrives and is read, every other large body waits and is
refused with 503 after 30 s.

```python
from inator_backend_kit import stream_request_body


@router.post("/imports")
@request_body_limit(1024 * MiB)
async def upload_import(request: Request, user: User = Depends(get_current_user)):
    async for piece in stream_request_body(request):
        ...  # collect 1 MiB, write it to disk
```

The body counts with at most `held_bytes` (default 4 MiB) in `max_held_bytes`
and not at all in `max_parsed_bytes`, until the request ends. `held_bytes` is
what the route keeps at its peak, copies included; the default suits one that
collects 1 MiB before each write. With the default budgets some thirty such
uploads run at once, and more wait for their turn. The route's cap, the
timeouts and the 408 for a body that stopped while others wait stay.

It is a call and not a marker so that it holds only once the dependencies have
let the request in, and only for a body nobody has read before: on a route
with a body parameter, which FastAPI reads whole before the sign-in is checked,
it changes nothing. A route that keeps the body or parses it in memory uses
`request.body()`; a multipart form with files counts in full as before.

### Refusals in the OpenAPI document

A route's handler is not the first thing that can answer. The dependency that
authenticates the caller answers 401, the one that resolves the workspace and
role answers 400, 403 or 404, a rate limiter answers 429, and the body cap
answers 413 or 408. `setup_inator_app` lists these on each operation of
`app.openapi()` and the served `/openapi.json`, so a client that decides by
status (stop on a 4xx, retry later on a 429) can read them from the contract.
An application writes nothing for it; it regenerates its tracked document
after the bump.

Only what a route can really answer is listed:

| the route runs | listed |
|---|---|
| `get_jwt_user`, `get_api_token_user`, `get_current_user` (`make_get_current_user`, `make_api_token_auth`, `make_jwt_or_token_auth`) | 401 |
| `make_get_current_workspace` | 400 `workspace_id_invalid` / `workspace_required`, 401 `api_token_workspace_missing`, 403 `workspace_mismatch` / `workspace_unavailable`, 404 `workspace_not_found` |
| `make_require_workspace_roles` | 403 `workspace_read_only` / `workspace_role_invalid` |
| `make_workspace_operation_dependency` | 403 `workspace_role_invalid`, and 403 `workspace_read_only` on every method except its `read_methods` |
| a `SlidingWindowRateLimiter` as a dependency (`Depends(limiter)`) | 429 with `Retry-After` |
| a request body, while `request_body_limits` is installed | 413 `request_body_too_large` with the route's limit in the text; 408 `request_body_timeout` when a body timeout is set; 503 `request_capacity_busy` with `Retry-After` when a shared budget is set |

A dependency counts wherever it is declared: on the route, on its router, in
`include_router(dependencies=...)`, or inside another dependency.

A status the route documents itself (`responses=`,
`application_error_responses`) keeps what the application wrote and lists the
refusal next to it: the description gains the refusal's text and codes, and
the body schema gains the refusal as an alternative. Two canonical
`{"detail": {"code", ...}}` bodies become one whose `code` enum has the
application's codes and the kit's; a body of another shape (the
application's own model) stays under `anyOf` with the refusal. An entry
without a JSON body gets the description only, because the document would
otherwise claim the refusal's shape for the application's own answers.

The kit's own routes also list what their handlers refuse: 401 on login and
refresh, 400 and 409 on registration, 403 for a missing or foreign `Origin`
when browser sessions are on, the `current_password_invalid`,
`password_policy_violation` and `password_change_requires_browser_session`
codes of `POST /auth/password`, 400 / 404 / 409 on the token and invite
routes, and every 429 (sign-in, registration, invite guesses, refresh,
password attempts, profile updates) with its `Retry-After` header.
A limit that is switched off is not listed. A 422 with a code stands next to
FastAPI's validation error under `anyOf`.

Not covered, because nothing in the route's declaration shows it: the body
cap on a handler that reads the body from `Request` (`await request.body()`,
`request.stream()`) instead of declaring a body parameter. Such a handler is
still capped and answers 413; document it on the route.

An application's own dependency declares its refusal the same way:

```python
from inator_backend_kit import DependencyErrorResponse, declare_dependency_error_responses

declare_dependency_error_responses(
    require_enabled_feature,
    DependencyErrorResponse(403, "The feature is disabled", codes=("feature_disabled",)),
)
```

A handler that refuses a request itself is declared the same way, with the
handler function in place of the dependency; for one that calls
`limiter.check(request)` in its body:

```python
from inator_backend_kit.rate_limit import RATE_LIMITED

declare_dependency_error_responses(upload_report, RATE_LIMITED)
```

Errors of the application's catalog still go through
`application_error_responses`.

A statement PostgreSQL cut off or rolled back so that a retry can succeed (a
timeout, a deadlock's victim, a serialization failure) answers 503
`database_busy` with `Retry-After` (see "Async database sessions"). A deadlock
needs no timeout, so every application on PostgreSQL can answer it. It is not
listed by default (that would change every application's OpenAPI document):
an application on PostgreSQL declares it on its session dependency, and every
route that runs the dependency lists it:

```python
from inator_backend_kit import DATABASE_BUSY_RESPONSE, declare_dependency_error_responses

declare_dependency_error_responses(get_db, DATABASE_BUSY_RESPONSE)
```

`codes` are the `detail.code` values of the canonical
`{"detail": {"code", "message", "params"}}` body; without codes the body is
`{"detail": "<message>"}`. `except_methods` keeps a write-only check off the
read methods. An application that builds its document without
`setup_inator_app` calls `install_dependency_error_responses(app,
request_body_limits=...)` once.

### Disk-space guard for file stores

An application that writes files (replay chunks, uploaded documents) gets no
warning before its disk is full: the write dies with `ENOSPC`, the client
retries in a loop, and `/api/ready` stays green because the database still
answers. `DiskSpaceGuard` puts a reserve in front of such a store:

```python
from inator_backend_kit import DiskSpaceGuard, disk_reserve_bytes_from_env
from inator_backend_kit.disk_space import INSUFFICIENT_STORAGE

# composition root
replay_guard = DiskSpaceGuard(settings.replay_dir, disk_reserve_bytes_from_env())

install_application_error_handler(
    app,
    catalog={
        # ...
        INSUFFICIENT_STORAGE: application_error_http_spec(
            ErrorKind.INSUFFICIENT_STORAGE
        ),
    },
)
setup_inator_app(app, ..., readiness_checks=(replay_guard.readiness_check,))

# the file-store adapter, immediately before each write
replay_guard.check()
path.write_bytes(chunk)
```

- **Free space** is `f_bavail * f_frsize` from `statvfs` on the store
  directory: what an unprivileged writer can actually use. It is measured on
  every call; freeing space is enough to recover, nothing is cached.
- **Writes.** `check()` raises `InsufficientStorageError` while free space is
  below the reserve. Through the catalog that is HTTP 507 with the canonical
  envelope, code `insufficient_storage`, message `Not enough free disk space
  to store this write`, no params. Each refusal logs one warning with the
  directory and both numbers. A store that must not share the code can pass
  `error_code="replay.insufficient_storage"` and register that instead.
- **HTTP routes only.** The catalog is the FastAPI adapter: it renders the
  507 for an error raised while handling an HTTP request. A write that
  happens on a WebSocket, in a background task or in a recorder fed by a
  socket never reaches the catalog. Such a writer catches
  `InsufficientStorageError` itself and turns it into its own transport
  signal (for a WebSocket, a dedicated close code the client treats as
  back-off, not as a reconnect). Letting it fall into a generic
  `except Exception` recreates the retry loop the guard exists to stop.
- **Readiness.** `readiness_check` is a readiness contributor (see below):
  `/api/ready` answers 503 with
  `{"ok": false, "reason": "insufficient_storage: free disk space is below the configured reserve"}`,
  so a deploy fails its smoke instead of going live on a full disk. Liveness
  stays 200 and reads keep working; the orchestrator must not restart the
  process for this.
- **Startup** does not depend on free space. Refusing to start would take the
  reads down too and would not free a byte.
- **Reserve.** `disk_reserve_bytes_from_env()` reads `DISK_RESERVE_BYTES` as
  plain bytes, 512 MiB (`536870912`) when unset, and stops the process on
  anything else (a unit suffix, whitespace, an empty value). Pass `name=` for
  a per-store variable. See
  [deployment configuration](docs/deployment-configuration.md).
- **Tests** pass `statvfs=` a fake returning `f_bavail`/`f_frsize`; production
  code passes nothing and gets `os.statvfs`. A directory that cannot be
  inspected raises `OSError` from `free_bytes()`, which readiness turns into
  the opaque 503 and a write into a 500: that is a deployment fault, not a
  full disk.

The guard is a reserve, not a quota: it does not count what one workspace or
user has stored.

### File storage and photos

Applications that keep uploaded files on a local directory (photos, scans,
documents) share four modules. They are imported from their modules, not
from the package facade; `photos` needs the `photos` extra (Pillow, and
python-multipart for the upload routes of `avatars` and `workspace_avatars`):

```toml
dependencies = ["inator-backend-kit[photos]==<version>"]
```

```python
from enum import StrEnum

from inator_backend_kit.file_storage import DiskFileStore
from inator_backend_kit.photos import Crop, PhotoDecoder


class Variant(StrEnum):  # the stored objects of one file id; values are suffixes
    ORIGINAL = "orig"
    THUMBNAIL = "thumb"


store = DiskFileStore(settings.files_dir, variants=Variant)
decoder = PhotoDecoder(refuse=errors.unsupported_file, preview_edge=1600)

made = decoder.decode(upload)          # content_type, upright width/height, WebP variants
store.check_free_space()
store.write(workspace_id, file_id, {Variant.ORIGINAL: upload, Variant.THUMBNAIL: made.thumbnail})
square = decoder.portrait(upload, Crop(x=0.1, y=0.1, w=0.2, h=0.25))
```

- **`DiskFileStore`** keeps `<root>/<workspace id hex>/<file id hex>.<variant>`:
  no part of a path comes from the client. Each variant is written to a
  temporary name, fsynced and renamed (then the directory is fsynced); a
  failed write removes the variants it already wrote. Reads never follow a
  symlink. `remove()` deletes every variant and only logs a failure (call it
  after the commit that forgets the file). The default `guard` is a
  `DiskSpaceGuard` on the root with `DISK_RESERVE_BYTES`.
- **`PhotoDecoder`** judges a file by its bytes (JPEG, PNG, WebP, AVIF; a JPEG
  with an MP index is a JPEG) and decodes it within a budget for a 1 GiB
  container: one decode at a time per process, on a thread of its own (the
  caller waits), a per-format pixel budget
  (`MAX_DECODED_PIXELS`: 40 MP JPEG/PNG, 16 MP WebP/AVIF), JPEG `draft`
  decoding at a reduced scale with the budget on the declared size for a
  JPEG whose first scan carries fewer components than the frame
  (progressive, one scan per component), lossless and hierarchical JPEG
  frames refused (libjpeg-turbo ignores the scale there and overruns the
  buffer). No full-size copy is made; variants are WebP without metadata.
  `refuse` builds the application's own 422; `thumbnail_edge` (480),
  `preview_edge` (none), `portrait_edge` (256) and the qualities are the
  per-app knobs, and `max_decoded_pixels` is a mutable copy every call reads.
  `decode(read_exif=...)` hands the parsed EXIF to the application (a GPS
  reader) inside the decode. `photo_type()` and `verified_type()` tell
  whether a file is a photo without decoding it (a photo stored as a
  document). `is_pdf()`, `is_plain_text()` (UTF-8, no NUL, not markup),
  `clean_name()` (last path segment, `tidy` = control characters removed by
  default, NFC, 200 characters), `download_name()` and `sha256()` cover the
  rest of an upload.
- **`runtime_launcher.launch()`** is the privileged launcher below for a file
  store: as root it hands the store to 10001:10001 for the API and the storage
  probe (not for `--migrate-only` / `--migration-preflight`), spools
  multipart uploads on the store (`TMPDIR=<root>/.multipart-spool`), drops to
  the app identity and execs the command. The application keeps a short
  script run with `python -I -S`, because the virtualenv must be added
  before the kit can be imported:

  ```python
  import sys
  from pathlib import Path

  sys.path.append(
      f"/app/backend/.venv/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages"
  )
  from inator_backend_kit.runtime_launcher import launch

  if __name__ == "__main__":
      launch(sys.argv[1:], storage_root=Path("/app/thing-files"), storage_name="thing-files")
  ```
- **`python -m inator_backend_kit.storage_probe --root <store> --hold-ready-file <path>`**
  is the release-test Compose service that proves the launcher handed a
  fresh root-owned volume over: it must run as 10001:10001 with no
  capabilities, spool on the store, write, read and remove a file, then it
  writes the ready file and holds. It opens no database.

The original upload is the application's to keep: the kit never rewrites
it, so its EXIF (and GPS) stays as uploaded.

#### Downloads, upload commits and reconciling the store

```python
from inator_backend_kit.file_responses import FileCache, file_etag, stored_file_response
from inator_backend_kit.file_storage import write_then_commit

stored = await anyio.to_thread.run_sync(store.open, workspace_id, file.id, Variant.THUMBNAIL)
if stored is None:
    raise errors.file_not_found()
return stored_file_response(
    stored,
    request=request,
    media_type="image/webp",
    file_name=name,
    cache=FileCache.IMMUTABLE,  # a file id's bytes never change
    etag=file_etag(file.sha256, Variant.THUMBNAIL, name),
)
```

- **`DiskFileStore.open()`** returns a `StoredObject` (an opened handle and
  its size; no symlink followed, only a regular file) or `None`.
  **`stored_file_response()`** streams it in 64 KiB chunks read off the event
  loop and closes it however the response ends, so a 25 MiB document costs
  one chunk of memory, not 25 MiB per download. It sets `Content-Length`,
  `Content-Disposition` (ASCII fallback + UTF-8 name, also as
  `content_disposition()`), `nosniff` and a sandboxing CSP. The default
  `disposition="inline"` suits images; send a PDF as `"attachment"`, because
  Chromium's PDF viewer does not open inside the sandbox. `cache` is
  `FileCache.IMMUTABLE` (`private, max-age=31536000, immutable`: content
  addressed by its file id, such as photos and their thumbnails),
  `REVALIDATE` (`private, no-cache`) or `NO_STORE` (`private, no-store`: a
  document whose deletion or the reader's removal must take effect at once).
  With an `etag`, a matching `If-None-Match` is a body-less 304. `read()`
  stays for code that needs the bytes (decoding, exports).
- **`write_then_commit(store, ws, file_id, contents, commit, committed=...)`**
  writes the variants, runs the transaction that adds the row, and when that
  fails removes the files only if `committed()` answers `False` (known not to
  commit). A commit can fail after the server applied it, or while it is
  still applying it (lost acknowledgement, cancellation, a slow WAL flush);
  removing the bytes then leaves a row whose file is gone. `None` ("not
  known yet") is asked again every 0.2 s; if it stays unknown, the check
  fails or 10 s pass, the files stay for the reconcile tool. A fresh-session
  "does the row exist?" is **not** conclusive (it answers no while a COMMIT
  is being applied); use **`CommitCheck(session_factory, row_exists)`**:
  call `await check.capture(session)` inside the transaction just before its
  COMMIT and pass `committed=check`. On PostgreSQL it reads the captured
  transaction's `pg_xact_status` (committed / aborted / in progress); without
  a captured id (the failure came before the COMMIT, or SQLite) it asks
  `row_exists(fresh_session)`:

  ```python
  check = CommitCheck(lambda: AsyncSession(db.bind), row_exists)

  async def commit():
      async with uow_factory() as uow:
          db.add(FileRow(id=file_id, ...))
          await check.capture(db)
          await uow.commit()

  await write_then_commit(store, ws, file_id, contents, commit, committed=check)
  ```
- **`write_all_then_commit(store, ws, files, commit, committed=...)`** is the
  same for several files whose rows one transaction adds (a batch upload):
  `files` maps each file id to its variants, and one decision covers the
  batch, so every file stays unless `committed()` answers `False`, and then
  they all go. The disk reserve is asked before each file; a refused or
  failed write part-way removes the files already written and runs no commit. `row_exists` may ask for any one of the batch's rows:
  they commit together.
- **`inator_backend_kit.file_reconcile`** compares a store directory with the
  rows: `reconcile_file_store(root, Variant, rows)` reports unreferenced
  objects, rows whose required variants are missing, stale `.tmp`/`.part`
  names and multipart spool files, and anything unrecognised; files younger
  than the grace (1 h) are left alone, because an upload's bytes land before
  its row. `delete_orphans(report)` removes unreferenced objects and stale
  temporaries after re-checking each path; rows with missing files are only
  reported (a backup may still hold the file), unrecognised entries never
  touched. The application owns the rows: `StoredFileRef.of(ws, file_id,
  required, optional)` per row. `reconcile_cli(argv, [ReconcileTarget(...)])`
  is the operator command (dry run, `--delete`, `--grace-hours`, exit 1 when
  something is left; `--delete` with a grace under 1 h also needs
  `--application-stopped`, because a running application has uploads between
  their write and their commit; `--delete` against rows that name no file
  while the store holds some deletes nothing and exits 2, since that is
  usually a database not restored yet or the wrong `DATABASE_URL`, unless
  `--database-names-no-file` says the empty database is right; a store whose
  rows normally name no file, such as finished imports' archives, sets
  `ReconcileTarget(may_name_no_file=True)` and is cleaned without the flag,
  unless another store of the same run is refused); an
  application wraps it in a script that
  reads its rows, and documents it next to its backups. Run it by hand after a restore
  or when the disk fills, never on a schedule in production.

## What's in the kit

| Symbol                  | Purpose                                                      |
|-------------------------|--------------------------------------------------------------|
| `SecurityConfig`        | dataclass for JWT secret + TTLs                              |
| `hash_password` / `verify_password` | bcrypt wrappers                                    |
| `PasswordWorkLimiter`   | bounded off-loop bcrypt work for async auth/reset routes     |
| `make_access_token` / `make_refresh_token` / `decode_token` | JWT helpers     |
| `make_get_current_user` | builds the standard Bearer auth dependency for your project  |
| `create_auth_router`    | factory for /register, /login, /refresh, /me, PATCH /me     |
| `BrowserSessionConfig`  | opt-in stateful HttpOnly refresh-cookie mode for browsers     |
| `make_version_router`   | minimal `{"version": "…"}` endpoint                          |
| `get_app_version`       | immutable runtime version resolver                           |
| `ensure_first_invite`   | deprecated: bootstrap invite (7 days) seeded at startup; code never logged |
| `bootstrap_from_env`    | first account registers with `BOOTSTRAP_CODE` and is the admin |
| `create_admin_router`   | `/admin`: accounts (disable, reset, admin flag, delete hook) and instance settings |
| `create_tokens_router`  | `/tokens` GET/POST/DELETE for long-lived API tokens; `GET /tokens/whoami` (with `get_token_user`) answers who a token is |
| `make_api_token_auth`   | dep that resolves `X-API-Token` header → User                |
| `make_jwt_or_token_auth`| dep accepting EITHER Bearer JWT OR `X-API-Token`             |
| `setup_inator_app`      | shared middleware, auth/system routes, DB readiness and SPA   |
| `DeliveryConfig` / `production_spa_delivery` | opt-in gzip, cache and browser headers |
| `inator_spa_delivery` | canonical Inator CSP, Permissions-Policy, HSTS and delivery |
| `RequestBodyLimits` / `request_body_limit` | default-on 413/408/503 request-body caps and shared memory budgets, enforced before parsing and auth |
| `stream_request_body` | reads a raw body a route writes to disk as it arrives; it counts in the shared budget with what the route keeps in memory |
| `read_multipart_form` | parses a route's own multipart form, keeping the 413/408 instead of calling it a malformed form |
| `OutboundTargetPolicy` | refuses loopback, private, link-local, metadata and other internal targets for user-supplied URLs and hosts (SSRF) |
| `outbound_policy_from_env` / `ntfy_policy_from_env` | an `OutboundTargetPolicy` an operator widens with `<PREFIX>_ALLOWED_NETWORKS`, narrows with `<PREFIX>_BLOCKED_NETWORKS` (NTFY for ntfy topic URLs) |
| `CheckedTarget` | what `OutboundTargetPolicy.checked_url` / `checked_host` return: the addresses judged in one resolution, for a dial pinned to them |
| `DiskSpaceGuard` / `disk_reserve_bytes_from_env` | 507 on writes and 503 readiness while a file store's disk is below `DISK_RESERVE_BYTES` |
| `NotReady` | readiness contributor result that puts a public reason in the 503 body |
| `SupervisedWorkers` | long-lived background tasks restarted with backoff after they fail, and 503 readiness while one is down |
| `EngineConfig` / `create_async_session_bundle` | bounded async DB pool, session factory and optional PostgreSQL session timeouts |
| `PoolPressureConfig` | optional low-noise high/exhausted/recovered pool logging |
| `AlembicMigrationRuntime` | locked one-shot upgrade and read-only revision preflight |
| `run_migration_entrypoint` | self-hosted auto-migrate plus managed deploy CLI |
| `PostgresReleaseHarness` | disposable PostgreSQL databases and Alembic release-rehearsal lifecycle |
| `PostgresReleaseGate` / `release_gate_harness` | declarative release-gate scenarios: Alembic/entrypoint drivers, revision plan, fail-closed expected failures |
| `MetadataSchemaContract` | runtime reflection check against app-owned SQLAlchemy metadata, including enabled PostgreSQL triggers with their event and call |
| `workspace_guard_triggers` | derives the workspace-guard trigger map from metadata for `MetadataSchemaContract` |
| runtime security primitives | fd-pinned storage ownership and verified privilege drop |
| `SlidingWindowRateLimiter` | bounded in-process FastAPI request limiter |
| `StrictRequestModel` / bounded validators | reject extra fields and cap strings, collections, URLs and JSON |
| `bounded_string(single_line=...)` / `validate_storable_text` | 422 for NUL and lone surrogates in every bounded string; `single_line` also for Tab, line breaks and control characters |
| application errors / HTTP adapters | transport-neutral failures with an explicit fail-closed app catalog |
| `application_error_responses` | a route's OpenAPI `responses=` built from the codes it raises and the app's error catalog |
| `DependencyErrorResponse` / `declare_dependency_error_responses` | the refusals a dependency answers before the handler, or a handler raises itself (401, 403, 429, …), listed in OpenAPI by `setup_inator_app` |
| semantic response models | strict computed/ORM projections plus explicit extensible responses |
| `OperationContext` | verified scalar actor/workspace context for commands and queries |
| `UnitOfWork` / `SQLAlchemyUnitOfWork` | top-level transaction contract and async-session adapter |
| `SQLAlchemyUnitOfWorkFactory` / `close_clean_read_transaction` | existing-session UoWs and safe provider-I/O release |
| architecture testing helpers | canonical HTTP composition, import direction, one-call route, transaction ownership and opt-in typed-ports checks |
| `fastapi_contract_snapshot` | deprecated (0.25.0, removed in 3.0): diagnostic route/dependency inventory |
| `IanaTimezoneName` / UTC bounds | strict IANA zones and DST-safe calendar ranges |
| `BoundedDatetime` / `BoundedAwareDatetime` / `BoundedDate` | user dates that convert to any offset without `OverflowError` |
| workspace audit guard  | request actor stamping and immutable workspace ownership       |
| workspace statement scope | opt-in workspace criteria on every ORM SELECT/UPDATE/DELETE |
| `hash_token` / `generate_token` / `parse_expires_in` | token helpers                  |
| `hash_secret` / `generate_secret` / `pepper_from_env` | peppered HMAC-SHA256 for stored bearer secrets |
| `SecretStorageFormat` / `Keyring` / `KeyringFile` | AES-256-GCM envelopes for recoverable secrets, file-backed keyring with rotation and a lookup digest (`secrets` extra) |
| `secrets_reset.SecretsReset` / `SecretWords` | the way back from a lost keyring: list, typed confirmation, erase, new keyring |
| `edit_conflicts.refuse_if_changed` / `mark_changed` | two people edit one record: a coded 409 with who and when |
| `EncryptedText` / `transform_secret_rows` / `ensure_database_keyring` | encrypted TEXT columns, legacy encryption and rotation, keyring-matches-database checks |
| `avatars.create_avatar_router` / `avatars.UUIDv7UserAvatarMixin` | Account avatars: upload with a square crop (re-encoded 256 px WebP, no metadata), remove, serve behind `can_view`; `avatar_me_extra` for `/auth/me`, `avatar_urls` for member lists (`photos` extra) |
| `workspace_avatars.create_workspace_avatar_router` / `workspace_avatars.WorkspaceAvatarMixin` | Workspace avatars: the same upload, crop and serving; owners and editors change it, members see it; `workspace_avatar_model=` on the workspace bundle puts `avatar` on `/auth/me` and `GET /workspaces` rows (`photos` extra, `docs/avatars.md`) |
| `workspace_management.create_workspace_management_router` / `workspace_management.UUIDv7UserWorkspaceInviteMixin` | Settings → Workspace's routes: make, rename and delete a workspace, members' roles, remove and leave (a workspace keeps an owner, a personal one stays its owner's), invite links good once; hooks for an application's own cleanup (provisional, `docs/workspace-management.md`) |
| `installer.render` / `installer.check` | the self-hoster's `install.sh` from the kit's template and an app's `install.toml`; `check` fails CI on a stale copy or values the Compose files contradict (`docs/installer.md`) |
| `push.PushSender` / `push.create_push_router` | Web Push: VAPID keys from the environment, subscribe/unsubscribe routes, send / replace / withdraw by tag, pruning of gone subscriptions (`push` extra) |
| `AgentCredentialPolicy` / `AgentCredentials` | issue, authenticate, recheck and revoke machine-agent credentials over an app-owned repository |
| `parse_entity_id` / `entity_id_parser_for_model` | integer-or-UUID boundary parsing |
| `uuid7` / `UUIDv7PrimaryKeyMixin` | RFC 9562 UUIDv7 IDs without a DB extension |
| `CreatedAtMixin` / `UpdatedAtMixin` / `SoftDeleteMixin` | shared lifecycle columns |
| `WorkspaceMixin` / membership mixins | UUIDv7 workspaces with integer or UUID users |
| `WorkspaceOwnedMixin` | UUIDv7 workspace ownership for domain records |
| actor audit / deleted-by mixins | integer- or UUID-user audit FKs |
| `make_get_current_workspace` | header/token/fallback workspace resolver |
| `create_workspace_dependency_bundle` | JWT/domain workspace wiring without router ownership |
| `operation_context_from_workspace` | verified ORM-backed workspace to scalar context snapshot |
| `make_workspace_operation_dependency` | method-aware write authorization, scalar projection and clean auth-transaction release |
| `make_personal_workspace_provisioner` | atomic one-personal-workspace registration hook |
| shared response models | concrete OpenAPI contracts for auth, invites, tokens and workspaces |
| `CursorCodec` / `CursorPage` | versioned, resource-bound keyset cursors |
| `CountedCursorPage` | opt-in cursor response with an endpoint-supplied filtered total |
| `apply_keyset` / cursor page builders | safe SQL ordering/filtering and page projection |
| `workspace_owned_row_or_404` | one-query workspace lookup without ID disclosure |
| `database_errors.is_unique_violation` | transport-free duplicate-key classification |
| `flush_or_409` / `commit_or_409` | duplicate-only IntegrityError translation |
| `archive_row` / `restore_row` / guards | small lifecycle helpers without generic CRUD |

`inator_backend_kit.architecture_testing` remains the stable import facade.
Its recursive HTTP composition, lexical transaction, and shared scope engines
are isolated internally so their implementations can evolve independently.

### Application architecture primitives

New application code imports pure errors, context, model bases and UoW
contracts from their direct modules. FastAPI mapping stays in `http_errors`:

```python
from inator_backend_kit.application_models import OrmResponseModel, StrictRequestModel
from inator_backend_kit.context import OperationContext
from inator_backend_kit.errors import ConflictError, ErrorKind
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)
from inator_backend_kit.uow import SQLAlchemyUnitOfWork, UnitOfWork
```

Every public application error code must appear in the app's explicit HTTP
catalog. Unregistered/internal errors fail closed to a generic HTTP 500. Only a
top-level command commits through its UoW; routes and leaf repositories never
commit.

**Deprecated since 0.25.0, removed in 3.0** (no application uses it;
importing `inator_backend_kit.fastapi_contracts` warns).
`fastapi_contract_snapshot()` is a diagnostic tool for inspecting the composed
application when reviewing a deliberate public-contract change:

```python
from inator_backend_kit.fastapi_contracts import (
    FastAPIContractPolicy,
    fastapi_contract_snapshot,
)


def inspect_effective_api_contract() -> None:
    from app.main import app

    snapshot = fastapi_contract_snapshot(
        app,
        policy=FastAPIContractPolicy(include_path_prefixes=("/api",)),
    )
    print(snapshot.route_count, snapshot.dependency_count, snapshot.sha256)
    print(snapshot.inventory)
```

The scanner walks mounted and otherwise effective `APIRoute` contexts and
serializes dependencies and compiled Path/Query/Header/Cookie/Body fields.
Secret-bearing values are redacted and default factories are never executed.
Consumer tests should assert public behavior, OpenAPI, security policy or an
independently documented architecture boundary. Do not freeze route/dependency
counts, digests, callable identities or the returned private inventory: those
are change-detector tests that fail on harmless refactors while adding no
behavioral confidence. The scanner's own tests use small synthetic applications
to validate its serialization and redaction semantics.

`ServiceError`, `install_service_error_handler()`, `commit_or_409()` and
`CursorCodec.decode_or_422()` remain available to migrate existing consumers
without changing wire responses. They are compatibility APIs, not templates
for new features. See the architecture contract for the staged migration
path.

`setup_inator_app()` resolves the application version, updates FastAPI's
OpenAPI metadata, and exposes the same value at `/api/version` as
`{"version": "1.2.3"}` (`HEAD` answers with the `GET` status and headers, for
uptime monitors). Production images provide the CI-resolved SemVer in
`/app/VERSION`; a missing file falls back to `APP_VERSION` for explicit local
configuration and finally to `0.0.0+local`. Runtime Git inspection and package
metadata are deliberately not part of this contract.

The setup also installs a liveness endpoint at `/api/health` and a
database-aware readiness endpoint at `/api/ready`. Readiness executes
`SELECT 1` through the supplied `get_db` dependency and returns HTTP 503 with
`{"ok": false}` while SQLAlchemy reports the database unavailable. Both paths
follow a custom `api_prefix`.

`readiness_checks=(...)` adds application contributors. Each is an async
callable that receives the request-scoped session and returns `None` or
`True` (ready), `False` (not ready, opaque `{"ok": false}`), or
`NotReady(reason)` from `inator_backend_kit.readiness`, which answers
`{"ok": false, "reason": "..."}`. A contributor that raises also yields the
opaque 503. The reason is public, so keep it to a stable code and a short
operator-facing sentence without paths or hostnames. Liveness never runs the
contributors: a not-ready instance keeps running and serving what it can.
`AlembicMigrationRuntime.schema_at_head_readiness_check()` is one such
contributor (see the migration runtime below).

### Supervised background workers

A feed reader, a delivery loop or a scheduler that runs next to the routes
should not be a bare `asyncio.create_task`: when it raises, the task ends,
the work stops, and `/api/ready` stays green. `SupervisedWorkers` owns such
tasks for one process:

```python
from inator_backend_kit import SupervisedWorkers

workers = SupervisedWorkers()


async def start_background_workers() -> None:
    # The factories are called again for every restart.
    await workers.start(
        {
            "feed_reader": lambda: feed.run(session_factory),
            "telegram_sender": lambda: outbox.deliver_forever(session_factory),
        }
    )


setup_inator_app(app, ..., readiness_checks=(workers.readiness_check,))
app.router.add_event_handler("startup", start_background_workers)
app.router.add_event_handler("shutdown", workers.stop)
```

- A worker that raises is logged with its traceback; one that returns is
  logged as an error. Either is started again after `restart_delay_seconds`
  (default 1 s), doubling for every stop in a row up to
  `max_restart_delay_seconds` (default 60 s). A run that lasted
  `healthy_after_seconds` (default: the maximum delay) starts the delay over,
  so a worker that fails once a day restarts after 1 s, not 60.
- Only `stop` ends a worker for good. A `CancelledError` that reaches the
  supervisor while nobody cancelled it (it came from a task or future the
  worker awaited, cancelled by its owner) is a failure like any other:
  logged and restarted.
- While a worker waits for its restart, `readiness_check` answers
  `NotReady("background_worker_down: <names>")`, sorted and comma-separated,
  so the instance leaves the load balancer until every worker runs again.
  Names are 1–64 letters, digits, `_`, `.` or `-`; `start` refuses others,
  because they are public in that reason.
- `start` refuses while workers run; `stop` cancels every worker, waits for
  them (cleanup in their `finally` runs), and may be called twice. A stopped
  supervisor can start again.
- `logger=` keeps the application's logger name in the log lines; `clock=`
  and `sleep=` are for tests.
- The workers are process-local: with several replicas every replica runs
  each worker, so one that must run once per deployment claims its work
  with a lease of its own.

Every response under `api_prefix` carries `Cache-Control: no-store` unless
its route set a `Cache-Control` of its own, the kit's own 404 and 413 refusals
included: API answers hold a user's data, which a shared browser's disk cache
or a proxy must not keep. `api_cache_control=` picks another value and `None`
sets none. This includes HTML an API route serves (a user's uploaded
document, say): the delivery policy's `html_cache_control` is for the SPA
shell, not for API answers. The SPA and static assets keep the delivery
policy.

A job that runs every few minutes is a `PeriodicJob` under the same
supervisor: a run that raises is logged and the next one comes after the
interval, and `ready_after_first_run=True` keeps the instance not ready
(`periodic_job_not_started: <name>`) until one run succeeded:

```python
from inator_backend_kit import PeriodicJob

retention = PeriodicJob("log_retention", prune_old_logs, interval_seconds=3600,
                        initial_delay_seconds=60)
await workers.start({retention.name: retention})
# readiness_checks=[workers.readiness_check, retention.readiness_check]
```

`stop()` waits at most `stop_timeout_seconds` (default 10) and names the
workers that ignored their cancellation, so the shutdown steps after it run.
asyncio's teardown still waits for such a worker, so a worker must end when
cancelled for the process to exit.

`stale_after_seconds=` also makes the job not ready (`periodic_job_stale:
<name>`) once no run has succeeded for that long. `drain_on_stop=True` lets a
run in flight finish when the job is stopped, for a run that must not stop
halfway; `stop_timeout_seconds` stays the hard bound (past it, the loop's
teardown cancels the run), so size it for the longest run.

### Work-queue leases

A worker that must process each row of an outbox or job table once, with
several workers or replicas, needs a claim that survives its own death.
`inator_backend_kit.leases.LeaseQueue` is that claim on a table with a token,
an expiry, a due time and (optionally) an attempt count and last error
(`LeaseColumns` names them; defaults `lease_token`, `lease_expires_at`,
`available_at`, `attempt_count`, `last_error`):

```python
from inator_backend_kit.leases import LeaseQueue

queue = LeaseQueue(Outbox, lease_seconds=30, max_attempts=8)

async with session_factory() as session:
    leases = await queue.claim(session, limit=10, where=[Outbox.workspace_id == ws])
    await session.commit()  # the lease is visible while the work runs
    for lease in leases:
        try:
            await send(lease.row)
        except RateLimited as error:
            held = await queue.fail(
                session, lease, retry_after=error.seconds, count_attempt=False
            )
        except Exception as error:
            held = await queue.fail(session, lease, error=str(error))
        else:
            held = await queue.complete(session, lease, values={"delivered_at": now})
        # held is False when the lease expired and another worker took the row.
        await session.commit()
```

- `claim` takes due rows nobody holds (no token, or an expired lease) with
  `FOR UPDATE SKIP LOCKED`, gives them one token, an expiry and one more
  attempt. An expired lease is simply claimed again: the reclaim of a worker
  that died. A row whose lease expired on attempt `max_attempts` is closed
  with `last_error = EXPIRED_ON_LAST_ATTEMPT` instead of being offered again.
- `complete`, `fail` and `extend` are token-checked and answer False (or
  None) when the lease was lost. `complete` closes the row
  (`available_at = NULL`) unless `values` reopen it (a recurring job's next
  run, whose attempts start over) or `delete=True`; `fail` retries after `backoff(attempts)` seconds
  (default `exponential_backoff(5, 3600)`), or closes the row at the cap or
  with `retry=False`.
- Nothing commits; every method takes `now=` so tests move the clock. One-shot
  sweeps and fenced single-owner leases (fitness workouts) are different
  shapes and stay in the applications.

### Server-sent events that recheck access

A route's dependencies authorize an event stream once, when it opens.
`event_stream` keeps checking: it calls the application's `recheck` every
`recheck_seconds` (default 60) and, when it answers `False` or raises, sends
one `revoked` event (`{"reason": "access_revoked"}` unless `revoked_data=`)
and ends the stream. A quiet stream gets a `: keep-alive` comment every
`keepalive_seconds` (15); `max_age_seconds` ends a stream so `EventSource`
reconnects through the dependencies. A client that takes nothing of what is
being sent for `send_timeout_seconds` (60) loses its stream, since no recheck
runs while the server waits for it; a slow client that keeps reading stays. For
each stream dropped this way uvicorn logs one line at ERROR, "ASGI callable
returned without completing response.", which needs nobody's attention. The
response carries
`Cache-Control: no-cache` and `X-Accel-Buffering: no`.

```python
from inator_backend_kit import ServerSentEvent, event_stream


@router.get("/{account_id}/events")
async def account_events(account_id: UUID, request: Request,
                         user=Depends(get_current_user)):
    session_id = current_session_id(request)

    async def still_allowed() -> bool:
        # Runs outside the request's dependencies: open a session.
        async with session_factory() as db:
            return await session_is_live(db, session_id) and await can_read(
                db, user.id, account_id
            )

    async def frames():
        async for change in watch(account_id):
            yield ServerSentEvent(change.as_json(), event="change")

    return event_stream(frames(), recheck=still_allowed)
```

`recheck` is required; pass `None` only for a stream with nothing to protect.
A `str` frame is the data of an unnamed event. A client disconnect or server
shutdown cancels the stream and closes `frames`; serve with `serve_app` so
shutdown does not wait for open streams.

### Serving with a bounded shutdown

uvicorn waits for every open connection before it runs the lifespan shutdown,
and an open server-sent-events stream never closes by itself: with its default,
a deploy with one browser tab open waited until Docker killed the container,
and the shutdown (workers, database pool) never ran. `serve_app` cancels the
remaining connections after `graceful_shutdown_seconds` (default 5):

```python
from inator_backend_kit import app_starter, run_migration_entrypoint

run_migration_entrypoint(runtime, start_application=app_starter("app.main:app"))
# or directly: serve_app("app.main:app", host, port, workers=1)
```

Other keyword arguments go to `uvicorn.run`; `uvicorn` stays the
application's dependency.

### API docs switch

`setup_inator_app` serves the interactive docs pages at the app's
`docs_url` and `redoc_url` (FastAPI's `/docs`, `/redoc`) when
`ENABLE_API_DOCS` is on, which it is when unset; `ENABLE_API_DOCS=0` (or
`false`/`no`/`off`, or blank) removes both, and
`setup_inator_app(api_docs=False)` decides in code. Anything else refuses to
start. The OpenAPI document at `openapi_url` stays served either way: ci-kit's
deploy smoke reads it. The docs pages get `API_DOCS_CONTENT_SECURITY_POLICY`,
which lets Swagger UI and ReDoc load from their CDN; every other answer keeps
the delivery policy.

### CORS and browser delivery

`setup_inator_app()` is same-origin by default. It does not install CORS
middleware unless `cors_origins` contains explicit origins:

```python
setup_inator_app(
    app,
    # ...
    cors_origins=("https://separate-frontend.example",),
)
```

Do not configure the application's own origin: browsers do not apply CORS to
same-origin requests, and Vite development servers should proxy `/api`.
Command-line, agent and server-to-server requests are also outside the CORS
model. Wildcard origins are rejected because bearer headers such as
`Authorization` and `X-API-Token` would otherwise expose authenticated data to
arbitrary cross-origin JavaScript.

**Migration from versions before this contract:** an omitted `cors_origins`
used to install wildcard CORS. It now disables cross-origin browser access. If
an application genuinely has a separate browser frontend, list each exact
`http://` or `https://` origin (scheme, host and optional port, without a path).

Compression and delivery headers are separately opt-in. Inator SPAs can use
the shared browser policy without copying the same CSP and Permissions-Policy:

```python
from inator_backend_kit import inator_spa_delivery

setup_inator_app(
    app,
    # ...
    delivery=inator_spa_delivery(),
)
```

Use `production_spa_delivery(content_security_policy=...)` instead when an
application needs a materially different policy. Both helpers enable one-year
HSTS and therefore require HTTPS at the public boundary.

The delivery middleware gzip-compresses eligible responses, gives hashed
`/assets/` one-year immutable caching, keeps HTML revalidated, and adds
`nosniff`, frame and referrer headers. A permissions policy is opt-in because
applications may legitimately need browser capabilities.
`production_spa_delivery` also enables one-year HSTS; only use it when HTTPS
is guaranteed. CSP is required explicitly by that lower-level helper.
Byte-range and HTTP 206 responses stay uncompressed so media/range
semantics remain valid.

The middleware covers normal and handled-error application responses. The
public reverse proxy should still set the security headers with its equivalent
of `always`, so unhandled FastAPI errors and proxy-generated failures receive
the same policy. It must also forward `Accept-Encoding` and preserve upstream
`Content-Encoding`, `Vary` and `Cache-Control`; production smoke tests should
verify those headers through the public URL.

### Access log without codes and query strings (opt-in)

uvicorn's default access line writes the whole request target into the
container log: what someone typed into a search box, the `code` of a single
sign-on callback or a password-reset link, and the invite code in
`/api/workspace-invites/<code>/accept`. One setting keeps the line per
request, with method, path and status, and leaves those out:

```python
from inator_backend_kit.access_log import AccessLogPolicy

setup_inator_app(app, ..., access_log=AccessLogPolicy())
# with paths of the application's own that carry a code or token:
setup_inator_app(app, ..., access_log=AccessLogPolicy(secret_paths=("/l/{token}",)))
# a value that may hold a "/" comes last and takes the rest of the path:
setup_inator_app(app, ..., access_log=AccessLogPolicy(secret_paths=("/by-login/{login:path}",)))
```

```text
"POST /api/workspace-invites/{code}/accept HTTP/1.1" 200
"GET /join/{code} HTTP/1.1" 200
"GET /api/auth/oidc/sso/callback HTTP/1.1" 303
```

The kit's own routes and ui-kit's invite page are always covered, WebSocket
lines too (uvicorn writes those on `uvicorn.error`). A reverse proxy in front
keeps its own log. The older `install_query_string_free_access_log()` drops
only the query string of HTTP requests and still works.

### Async database sessions

Applications can share the same bounded, pre-pinged SQLAlchemy engine defaults
while retaining ownership of bundle lifetime and custom session hooks:

```python
from inator_backend_kit import EngineConfig, create_async_session_bundle

database = create_async_session_bundle(
    DATABASE_URL,
    config=EngineConfig(
        pool_size=20,
        max_overflow=10,
        pool_recycle_seconds=1800,
    ),
)


async def get_db():
    async with database.session_factory() as session:
        yield session
```

Server databases receive bounded pool sizing, timeout, recycle and pre-ping
settings. SQLite keeps its dialect-selected pool and enables foreign keys on
every connection. What people wrote stays out of the logs by default: neither a
failed statement's parameters nor the row PostgreSQL repeats in an error's
`DETAIL` is in the error's text (`EngineConfig(hide_parameters=False)` shows
both). The constraint, the column and the SQLSTATE stay readable. A failed
migration's error is the same.
Pass `session_class=...` when an application needs an `AsyncSession` subclass,
and call `await database.dispose()` during application shutdown.

A query nobody waits for any more, or a transaction left open across a slow
external call, holds a pooled connection and its locks. Bound both on
PostgreSQL with `EngineConfig(statement_timeout_seconds=60,
idle_in_transaction_session_timeout_seconds=300)`: each new connection runs
`SET statement_timeout` and `SET idle_in_transaction_session_timeout` in
autocommit, so a rolled-back first transaction cannot undo them. A statement
over the limit fails with SQLSTATE 57014; an idle transaction over it loses its
connection. Both default to `None`, which leaves the server's own setting
(including any `ALTER DATABASE`/`ALTER ROLE` default); SQLite and other
databases ignore them. They apply to the application's engine only:
`AlembicMigrationRuntime` builds its own, so a long migration is not cut off.

The usual statement over the limit is a write queued behind another
transaction's lock. `setup_inator_app` answers any statement over it (a slow
read too), a statement refused by
`lock_timeout` or `NOWAIT` (SQLSTATE 55P03), a deadlock's victim (40P01) and a
serialization failure (40001) with 503 and `Retry-After: 5` instead of a bare
500 (a deadlock happens without any timeout set):

```json
{"detail": {"code": "database_busy",
            "message": "The database is busy; retry after the Retry-After delay"}}
```

It logs one warning line with the method, path and SQLSTATE, without the
statement or its parameters. Every other database error stays a 500.
`setup_inator_app(database_busy_retry_after_seconds=...)` sets the delay;
`None` installs no handler. Without `setup_inator_app`, install
`make_database_busy_handler(retry_after_seconds=...)` for `DBAPIError`;
`is_database_busy(error)` is the classification alone.

### Alembic migration runtime

Self-hosted releases keep the familiar `docker compose pull && docker compose
up -d` behavior: with `AUTO_MIGRATE` unset, the application entrypoint waits
for connectivity, upgrades once under an app-specific advisory lock, validates
head and then starts the server. Managed deployments run the same image with a
one-shot `--migrate-only` service and `AUTO_MIGRATE=0` on the long-running app:

```python
# backend/scripts/entrypoint.py
from pathlib import Path

import uvicorn

from app.config import DATABASE_URL
from inator_backend_kit import (
    AlembicMigrationRuntime,
    MigrationRuntimeConfig,
    run_migration_entrypoint,
)
from scripts.schema_validation import (
    validate_head_schema,
    validate_preflight_revision,
)

BACKEND_ROOT = Path(__file__).resolve().parents[1]

runtime = AlembicMigrationRuntime(
    MigrationRuntimeConfig.from_env(
        app_namespace="exampleinator3000",
        database_url=DATABASE_URL,
        alembic_ini_path=BACKEND_ROOT / "alembic.ini",
    ),
    head_schema_validator=validate_head_schema,
    preflight_validator=validate_preflight_revision,
)


def main() -> None:
    run_migration_entrypoint(
        runtime,
        start_application=lambda host, port: uvicorn.run(
            "app.main:app",
            host=host,
            port=port,
        ),
    )
```

The optional head validator receives `(connection, expected_head)` after an
upgrade and during an at-head preflight. The optional preflight validator
receives `(connection, context)` inside a read-only transaction; it remains
application-owned because legacy cutover and revision-specific domain
assertions are not generic release fixtures. An empty database is accepted.
A non-empty unstamped database is always rejected; an application adopting a
legacy schema passes `allow_unstamped_database=True`, and its preflight
validator then decides. The validator adds checks, it never replaces the
refusal.
Unknown or multiple deployed revisions are always rejected centrally.

Alembic's `env.py` must honor the connection supplied by the runtime so the
advisory lock, migration and validator share one transaction:

```python
def run_migrations_online() -> None:
    external_connection = config.attributes.get("connection")
    if external_connection is not None:
        run_migrations_with_connection(external_connection)
        return

    # Keep the app's normal standalone Alembic engine fallback here.
```

`run_alembic_env` is that whole `env.py`: honour the runtime's connection,
otherwise open one from `database_url` (an async URL gets its sync driver),
enforce SQLite foreign keys on it, and render literal SQL offline:

```python
# db/migrations/env.py
from inator_backend_kit import run_alembic_env

from app.config import DATABASE_URL
from db.base import Base
import db.models  # noqa: F401  (registers every table)

run_alembic_env(Base.metadata, database_url=DATABASE_URL)
```

It applies the ini file's logging sections without disabling existing
loggers; extra keyword arguments go to `context.configure`.

`--migration-preflight` performs only revision/schema reads. PostgreSQL uses
`SET TRANSACTION READ ONLY`; SQLite uses `PRAGMA query_only=ON`. Connectivity
retries are controlled by `MIGRATION_CONNECT_ATTEMPTS` and
`MIGRATION_CONNECT_INTERVAL_SECONDS`; migration or validator failures are
never retried. `MIGRATION_LOCK_TIMEOUT_SECONDS` (default 300) bounds PostgreSQL
advisory-lock waiting. An `ALTER TABLE` that waits for a table lock queues
every later query on that table, and a deploy has stopped the writer while it
migrates, so the wait is downtime. Once the advisory lock is held, each
migration statement therefore waits at most
`MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS` (`statement_lock_timeout_seconds=`,
default 10) for a table lock, while a second migrator still waits the full
advisory-lock time: a statement over it fails with SQLSTATE 55P03, the
migration is rolled back and not retried, and the deploy restores the previous
release. A deploy behind a long transaction (a report, a backup, a forgotten
`psql` session) fails fast and needs a retry once it ends.
`MIGRATION_STATEMENT_LOCK_TIMEOUT_SECONDS=off` (`None`) lets every statement
inherit the advisory-lock timeout instead, as before 1.16.0. All four settings
are parsed strictly.

`runtime.schema_at_head_readiness_check()` is a `readiness_checks=` entry for
`setup_inator_app`: `/api/ready` answers 503 with `schema_not_at_head` while
`alembic_version` is not this image's head (a restore from backup, a manual
downgrade, another release that migrated under the running app). It costs one
SELECT per readiness request.

`require_unicode_case_folding` is True by default (since 1.5.0): every
application's lookups and unique indexes may rely on `lower()`
(case-insensitive logins, names, e-mail addresses, searches). `lower()`
follows the database's character type: in a database created with
`LC_CTYPE=C` (`initdb --no-locale`, `--locale=C`, some managed defaults) it
folds ASCII letters only, so `Änne` and `änne` are two values to a
`lower(login)` unique index and a lookup by the other spelling finds nothing.
Nothing fails; the data is simply wrong. So `upgrade()` and `preflight()`
refuse such a PostgreSQL database first, before the advisory lock and any
validator, and leave it as it was:

```text
PostgreSQL database "app" folds case for ASCII letters only (encoding UTF8,
locale provider libc, LC_CTYPE "C"): lower('Ä') is not 'ä' there, so ...
Recreate it as a UTF8 database with a UTF-8 libc locale or an ICU locale, ...
AlembicMigrationRuntime refuses this database because
require_unicode_case_folding is True by default; an application whose lookups
and unique indexes do not rely on lower() beyond ASCII can pass
AlembicMigrationRuntime(..., require_unicode_case_folding=False) instead.
```

The refusal names the database, its encoding, locale provider, locale and
`LC_CTYPE`, says how to create a database that works (any libc `*.UTF-8`
locale, an ICU locale, or the builtin `C.UTF-8` of PostgreSQL 17 and newer;
then `pg_dump` and `pg_restore`), and how to opt out. An application without
`lower()` semantics that must keep migrating on a `C` database opts out:

```python
runtime = AlembicMigrationRuntime(
    config,
    head_schema_validator=validate_head_schema,
    require_unicode_case_folding=False,
)
```

SQLite is never refused.
`unicode_case_folding_problem(connection)` returns the same sentence (or
`None`) for an application's own check. Say the requirement in the
application's self-hosting notes as well: an operator fixes it by creating
the database differently, which is easiest before the first start.

`require_unicode_ctype=True` is for an application that relies on a feature
classifying characters by the database's libc `LC_CTYPE` whatever its
collation provider, such as `pg_trgm` (trigram search, `similarity()`). Under
a `C` or `POSIX` `LC_CTYPE` it takes every non-ASCII letter for a word
separator: `show_trgm('Привіт')` is empty. That happens even where `lower()`
folds Unicode, in a builtin `C.UTF-8` database created on a cluster
initialised with `C` (the database inherits `LC_CTYPE 'C'` from `template0`),
so `require_unicode_case_folding` accepts it. With the option, `upgrade()`
and `preflight()` also refuse a `C` or `POSIX` `LC_CTYPE`, at the same point
and in the same way, naming the database and its locale. An application that
needs both passes both; it is off by default, so an application without such
a feature keeps migrating on that database.
`database_locale.unicode_character_type_problem(connection)` returns the
sentence (or `None`).

Alembic is a kit runtime dependency. The synchronous DBAPI remains app-owned:
PostgreSQL consumers install `psycopg2`/`psycopg2-binary`, while SQLite uses
Python's built-in `pysqlite`. `resolve_sync_database_url()` converts the
standard async URLs without string replacement or credential re-rendering.
An asyncpg URL's options are spelled for libpq: `ssl` becomes `sslmode`
(`true`/`false` are `require`/`disable`; both at once are refused when they
differ), `timeout` becomes
`connect_timeout` rounded up to whole seconds (`7.5` waits 8 s; a value
that is not a positive number of seconds is refused by name), and the statement-cache and `command_timeout` options only
asyncpg knows (`prepared_statement_cache_size=0` for PgBouncer) are dropped,
so the app engine's URL also runs the migrations.

### Head schema contract

`MetadataSchemaContract` is the usual head validator. It compares the database
with the application's SQLAlchemy metadata: tables, columns, types, defaults,
keys, indexes and constraints. On PostgreSQL it also checks the triggers in
`required_postgresql_triggers`. Each one must exist and be enabled; a trigger
disabled with `ALTER TABLE … DISABLE TRIGGER` or made replica-only fails.
Pass a mapping instead of a list of `(table, trigger)` pairs to also fix what
each trigger does: its value is a `PostgresTriggerDefinition` or a plain
`(event, call[, options])` tuple, and each part is compared exactly with
`pg_get_triggerdef`. `options` is everything between the table and `EXECUTE`
(`FOR EACH ROW|STATEMENT`, `WHEN (…)`, …) and defaults to `FOR EACH ROW`, so a
statement-level or conditional copy of a row guard fails. The error names
every miss as missing, disabled, wrong event, wrong level or condition, or
wrong function.

`workspace_guard_triggers` derives that mapping for the workspace guards.
Every table with `workspace_id` gets the immutable-workspace guard, and every
foreign key from such a table to another such table gets the reference guard:

```python
# backend/scripts/schema_validation.py
from inator_backend_kit import MetadataSchemaContract, workspace_guard_triggers

from app.db.models import Base

validate_head_schema = MetadataSchemaContract.build(
    Base.metadata,
    required_postgresql_triggers=workspace_guard_triggers(
        Base.metadata,
        immutable_call="exampleinator_reject_workspace_move()",
        reference_call=(
            "exampleinator_guard_workspace_reference('{column}', '{target}')"
        ),
        exclude=("workspace_memberships",),
    ),
)
```

This expects `trg_<table>_workspace_immutable` fired `BEFORE UPDATE OF
workspace_id`, and `trg_<table>_<column>_workspace` fired `BEFORE INSERT OR
UPDATE OF <column>, workspace_id`. `immutable_name` and `reference_name`
change the names; the names and calls are format strings over `{table}`,
`{column}` and `{target}`. An application that keeps references inside the
workspace with composite `(id, workspace_id)` foreign keys instead of
reference triggers passes `reference_call=None` and gets only the immutable
guards. `exclude` removes a table both as an owner and as a reference target.
Merge in any other trigger the application needs:
`{**guards, ("events", "trg_events_audit"): None}` requires it without
checking its definition.

### PostgreSQL release rehearsals

`PostgresReleaseHarness` owns the mechanics shared by application release
gates: fail-closed administrator and database-name validation, disposable
database creation and reverse-order cleanup, and injected Alembic
upgrade/check/history/current/head commands. The synchronous DBAPI connection
factory and subprocess runner are injected, so this package does not select a
PostgreSQL driver or contact a database during configuration.

Administrator URLs must be query-free so driver-specific connection arguments
cannot override the validated authority. The default port boundary accepts an
omitted port or PostgreSQL's standard `5432`; consumers using another trusted
port declare it explicitly with `allowed_ports`, on `PostgresReleaseHarness`
or on `release_gate_harness(allowed_ports=(5433,))`. That is how a second
release server runs next to one that already holds 5432.

Applications continue to own migration fixtures, schema and data canaries,
role/owner/locale setup, and product-specific rollback assertions. When a
database needs custom creation options, pass app-owned `create_database` and
`drop_database` callbacks to `temporary_databases()`; generated names remain
bound to the shared `PostgresTemporaryDatabasePolicy`.

`PostgresReleaseGate(harness)` has the gate's half of the migration runtime's
`require_unicode_case_folding`, True by default as well. Before its first step
the gate refuses a scenario database that folds ASCII letters only, with the
same sentence (its opt-out names `PostgresReleaseGate`). Without the check, a
gate on a server whose default locale is `C` fails much later, in whichever
test first looks a non-ASCII value up by another spelling, and the failure
reads like an application bug.
`require_unicode_ctype=True` is the gate's half of the runtime option of that
name: the gate also refuses, before its first step, a scenario database whose
`LC_CTYPE` is `C` or `POSIX`.

`PostgresReleaseGate` runs a gate built on the harness from declared
scenarios. Each scenario is one disposable database and its steps: Alembic
and entrypoint drivers, revision assertions, and expected failures that must
fail for a stated reason and roll back completely. Application fixtures and
assertions stay in the app as `Step`s. See
[docs/release-gate-runner.md](docs/release-gate-runner.md) for the API and
for how an application moves its gate onto the runner.

### Release canary account

ci-kit's tagged-release smoke can sign in to the image under release before it
is published. It seeds the account into the disposable database of its own
stack with

```bash
RELEASE_CANARY_USERNAME=release-canary RELEASE_CANARY_PASSWORD=... \
  python -m inator_backend_kit.release_canary app.main:auth
```

where `app.main:auth` is the application's `create_auth_bundle(...)` result.
`AuthBundle.release_canary` (set whenever the dependencies come from
`create_backend_dependencies`, which now keeps its `session_factory`) creates
the account the way registration does, without an invite: the bundle's user
model, the registration username and password rules, `after_register_fn` (the
personal workspace, for example) and the user in one unit of work, so a
failing hook leaves no account. Running it again changes nothing. An account
that already answers to the username is accepted only if the password signs in
to it; any other is refused untouched. It prints
`{"user_id": ..., "created": true|false}` and never a credential. In ci-kit,
set `.ci/app.json` `tagged_release.canary.auth` and `.ci/smoke.json`
`sign_in` (ci-kit README, "Authenticated release canary"); nothing else in the
application changes.

### Privileged runtime launchers

`prepare_fd_pinned_ownership()` provides the common privileged storage
handoff used before a container runtime drops to its application identity. It
rejects nested mounts, symlinks, multiply-linked files, special files, device
crossings, inode replacement, and directory-membership races. The walk opens
every entry relative to a pinned directory descriptor and checks mountinfo at
both ends of the operation. Applications supply their storage name and error
factory so product-facing paths and messages remain local.

`drop_runtime_identity()` clears supplementary groups for root, changes GID
before UID, enables `PR_SET_NO_NEW_PRIVS`, then verifies effective identity,
the effective, permitted, inheritable, and ambient Linux capability sets,
supplementary groups, and `NoNewPrivs` from `/proc/self/status`.
`RuntimeFilesystemOperations` and
`RuntimeIdentityOperations` make the operating-system boundary injectable for
tests and constrained runtimes.

`runtime_launcher.launch()` composes both for an application whose file
store is one bind mount (see File storage and photos). An application with
other commands or directories (Health's document store) keeps its own
launcher with its command detection, product paths, special directories and
error classes.

### Public auth throttling

Registration, login and refresh are rate-limited per client by default. The
shared router uses bounded in-memory sliding windows, so this protects each
application process without introducing an external service. The public
primitive is also available for app-owned endpoints:

```python
from fastapi import Depends
from inator_backend_kit import SlidingWindowRateLimiter

image_proxy_limit = SlidingWindowRateLimiter(limit=60)


@app.get("/api/image", dependencies=[Depends(image_proxy_limit)])
async def image_proxy(): ...
```

The default key is the ASGI-resolved `request.client.host`. Behind a reverse
proxy, configure trusted proxy handling in the ASGI server so this value is
the real client address. The kit intentionally never trusts
`X-Forwarded-For` on its own. Multi-replica deployments that need a global
limit should use a shared external limiter; this primitive is process-local.

### Sign-in and registration refusals

`POST /auth/register` and `POST /auth/login` refuse with the kit's error
shape, `{"detail": {"code", "message", "params"?}}`, so a client branches on
the code and shows its own text. `message` keeps the English text these
routes answered before the codes existed. The constants are exported from
`inator_backend_kit.auth`.

| Route | Status | `detail.code` | When |
| --- | --- | --- | --- |
| register | 400 | `username_taken` (`USERNAME_TAKEN`) | an account already has this username |
| register | 409 | `username_or_email_taken` (`USERNAME_OR_EMAIL_TAKEN`) | a concurrent request registered the username or email first |
| register | 422 | `username_invalid` (`USERNAME_INVALID`) | the username breaks the policy; `params`: `min_length`, `max_length` |
| register | 422 | `password_policy_violation` (`PASSWORD_POLICY_VIOLATION`) | the password breaks the policy; `params`: `min_length`, `max_bytes` |
| register | 400 | `invite_code_invalid` (`INVITE_CODE_INVALID`) | the invite code is unknown, used, revoked or expired |
| register | 429 | `invite_failures_exhausted` (`INVITE_FAILURES_EXHAUSTED_CODE`) | all clients together spent the failed-invite budget; `Retry-After` |
| register | 429 | `registration_rate_limited` (`REGISTRATION_RATE_LIMITED`) | this client is over its registration limit; `Retry-After` |
| login | 401 | `invalid_credentials` (`INVALID_CREDENTIALS`) | the username is unknown or the password is wrong (one code: no username oracle) |
| login | 429 | `login_rate_limited` (`LOGIN_RATE_LIMITED`) | this client is over its login limit; `Retry-After` |

A field that is missing, not a string, or breaks a length limit of the login
form or of the other registration fields (`email`, `invite_code`, ...) still
gets FastAPI's validation list on either route, and a refused `Origin` a
plain 403. Only `invalid_credentials` means "wrong
username or password"; a UI that says so for a 429 or a 5xx misleads.

### First account, instance settings and the admin API

Opt-in, all three; an application that passes none of them behaves as
before.

```python
auth = create_auth_bundle(
    ...,
    invite_code_prefix="THING",
    setting_model=KitSetting,          # class KitSetting(KitSettingMixin, Base)
    bootstrap=bootstrap_from_env(),    # BOOTSTRAP_CODE
    delete_user_fn=delete_user_data,   # optional deletion policy
    disable_user_fn=revoke_own_invites,  # optional part of disabling
)
```

**`BOOTSTRAP_CODE`.** While the database has no user, `POST /auth/register`
takes this variable's value in `invite_code` (compared in constant time),
needs no invite, and makes the account `is_admin`. Once any user exists the
variable is ignored. `setup_inator_app` checks it at startup: no user and no
(or a blank) code refuses to start with `BootstrapCodeRequired: no users
yet: set BOOTSTRAP_CODE`, and no user with a code shorter than 16
characters refuses with `BootstrapCodeInvalid` (the code makes the admin, and
`GET /auth/registration` tells anyone the install is unclaimed); users and a
code still set log one warning that it can be removed, whatever its length. No message carries the value, and the kit never
generates, prints or logs a code or a setup link: container logs are kept,
shipped and shared, which is why `ensure_first_invite` stopped printing its
invite. The operator picks the value (`openssl rand -hex 16`), sets it like
any secret, registers, and removes it. Two first registrations at once make
one admin: each inserts the `bootstrap.claim` row of `kit_settings` in its
registering transaction, and its primary key admits one (the other answers
409 `bootstrap_already_claimed`). An application that already has users
starts unchanged; one with an empty database (a fresh CI database) needs the
variable to start.

**Accounts from the command line.** The operator can make the first account
without the bootstrap code, and set any account's password without the web
page, in the app container, naming the bundle as the release canary does:

```bash
docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.accounts \
    app.main:auth create --username anna [--admin]
docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.accounts \
    app.main:auth set-password --username anna [--revoke-api-tokens]
docker compose exec app /app/backend/.venv/bin/python -m inator_backend_kit.accounts \
    app.main:auth list
```

`AuthBundle.accounts` (set with the release canary's `session_factory`) runs
the routes' own code (`_account_rules.AccountRules`, which `/auth/register`
and `/auth/password-reset` use too).

- `create` checks the username and password with the registration rules and
  runs `after_register_fn` in one transaction. It skips the registration mode
  and invites. The first account of an empty install is the admin and inserts
  the `bootstrap.claim` row, as a registration with `BOOTSTRAP_CODE` does, so
  the code opens nothing afterwards (a deprecated bootstrap invite is spent
  too). `--admin` makes a later account an admin. Where password sign-in is
  off it is refused, as registration is.
- `set-password` ends what `/auth/password-reset` ends: the browser
  sessions and the push subscriptions. The API tokens keep working unless
  `--revoke-api-tokens` is given (or `token_revoked_on_password_change` is
  set); the line it prints says which. A reset code issued before is void.
- `list` prints `username`, `admin` or `-`, and the creation time (UTC),
  tab-separated, oldest first.

The password is never an argument (`ps`, shell history). On a terminal it is
asked twice with no echo. `--password-stdin` reads it from stdin, dropping one
trailing newline, for scripts (`printf '%s\n' "$pw" | docker compose exec -T
app ... --password-stdin`). Nothing secret is printed. Exit statuses: 0 done,
1 refused otherwise (password sign-in off, a concurrent first account, no
bundle), 2 usage (a password given as an argument too: argparse's echo of it
is suppressed, and options are never abbreviated, so `--password=...` is no `--password-stdin`), 3 username taken, 4 unknown username, 5 username or password
against the rules (or the two entries differ), 6 database unreachable.

**The setup script.** `inator_backend_kit.installer` holds the self-hoster's
`install.sh`, one POSIX `sh` script for every app with the kit's Compose
layout: it writes `.env` with generated secrets and the Compose files
(optionally with PostgreSQL beside the app), starts the app and makes the
first account with the command above, the password on stdin. An app keeps
its values (name, image, port, database name...) in `install.toml`, commits
the rendered script, and runs `python -m inator_backend_kit.installer check
install.toml` in CI so the copy cannot drift: [docs/installer.md](docs/installer.md).

**Instance settings** live in the `kit_settings` table (`KitSettingMixin`:
`key` `String(64)` primary key, `value` JSON, `updated_at`), not in the
environment, which stays for infrastructure and secrets. A key without a
row has the old behaviour as its default:

| Setting | Values | Default | Effect |
|---|---|---|---|
| `registration_mode` | `invite`, `open`, `closed` | `invite` | `open` registers without a code; `closed` answers 403 `registration_closed` |
| `invite_creators` | `all`, `admins` | `all` | `admins`: `POST /invites` answers 403 to the others |

An invite's lifetime is not a setting: it is `INVITE_TTL_DAYS` (below,
"Invites").

`GET /auth/registration` (public) answers `{mode, invite_code_prefix}`, with
`mode: bootstrap` while no account exists, for the sign-up page;
`GET /invites/settings` answers `{can_create}` for the invite panel.

**The admin API** (`/admin`, admins only; anyone else 403 `admin_required`)
needs `AdminUserFieldsMixin` on the user: `disabled_at`,
`password_reset_hash` (unique `String(64)`), `password_reset_expires_at`.

- `GET /admin/users`: username, created, last seen (the latest browser
  session activity or API-token use), admin and disabled flags, and what
  the admin may do to each account (below).
- `POST /admin/users/{id}/disable` revokes every browser session (so every
  access token too), deletes the API tokens, revokes the invites the account
  made that registered nobody yet, forgets its push subscriptions (with
  `push_subscription_model`) and blocks sign-in (403 `account_disabled`,
  said only after the right password); `/enable` undoes the block, not the
  rest. What else speaks for the account, such as the workspace invites it
  made, the application ends with `disable_user_fn(user, db)`: it runs in the
  same transaction, after the kit's part, and raising undoes all of it. A
  statement on workspace-owned rows covers every workspace only with the
  `INCLUDE_ALL_WORKSPACES_OPTION` execution option.
- `POST /admin/users/{id}/password-reset` answers `{code, expires}` once
  (24 hours); the user row keeps only its SHA-256, nothing logs it. The user
  sets a password with `POST /auth/password-reset {code, new_password}`,
  which spends the code and ends their browser sessions. Their API tokens
  end with it only when the admin asked for that with the code, in an
  optional body `{"revoke_api_tokens": true}` (a strict boolean, `false` by
  default, as in `POST /auth/password`), or with
  `token_revoked_on_password_change=True`. The choice is part of the code, so
  nothing new is stored and the user cannot drop it. Issuing a code
  changes nothing else: the current password and sessions last until the
  code is used. An admin gets no code for their own account (409
  `own_password_reset`, "Change your own password under Account → Change
  password; …"): spending it would sign them out everywhere and a lost code
  could lock them out.
- `PATCH /admin/users/{id} {"is_admin": bool}`; not one's own role (409
  `own_account`): another admin takes it. Taking the role while only admins
  may invite (`invite_creators: "admins"`) revokes the unused invites the
  account made.
- `DELETE /admin/users/{id}` runs `delete_user_fn(user, db)` in the
  deleting transaction; it deletes or reassigns the application's data, or
  raises `UserDeletionRefused(reason)` (409 `user_deletion_refused` with the
  reason). Without the hook the route answers 409
  `user_deletion_unavailable`.
- `GET`/`PATCH /admin/settings`.

The last enabled admin cannot be demoted, disabled or deleted (409
`last_admin`), and an admin cannot disable or delete their own account nor
take their own admin role (409 `own_account`). The admin rows are locked
before the count (`SELECT … FOR UPDATE` on PostgreSQL), so two admins
demoting each other at once leave one.

Every account the routes answer (the list, disable, enable, the role) is an
`AdminUserRowOut`: the account (with `avatar`, its picture's URL, when
`create_auth_bundle(avatar_model=UserAvatar)` names the avatars table, under
`avatar_prefix`, `/api` by default; null otherwise; the avatar router's
`can_view` has to admit admins, see `docs/avatars.md`) with `can_disable` (Enable too, for a
disabled one), `can_delete`, `can_change_admin`, `can_reset_password` and
`reasons` (`{disable, delete, change_admin, reset_password}`, null where the
action is on), so the page offers only what the server allows
(`@inator/ui-kit` `SettingsUsersPage`). The kit's own flags are its rules
above: one's own account ("That’s you: another admin can do this"; for
the reset code "Your own password: change it under Account → Change
password"), the last
enabled admin, no `delete_user_fn` ("This application doesn’t delete
accounts: disable it instead"), a disabled account's reset code ("Enable the
account first"). `admin_user_row_fn=(row, admin_id) -> row` has the
application's word on each row after them:

```python
def thing_rows(row: AdminUserRowOut, admin_id: str) -> AdminUserRowOut:
    return row.model_copy(update={"reasons": row.reasons.model_copy(
        update={"delete": "Thinginator doesn’t delete accounts: disable it instead"})})

auth = create_auth_bundle(..., setting_model=KitSetting, admin_user_row_fn=thing_rows)
```

Only the hook's `reasons` count: it words the kit's refusals and adds its
own; a refusal of the kit's stays one (a reason it clears is the kit's
again), and every `can_<x>` is `reasons.<x> is None`, so a row never offers
what the server refuses. `AdminService` builds the rows inside its unit of
work, before a command commits: a hook that raises, or answers what is no
row, rolls the command back (500, nothing changed).
`admin_user_rows(users, actor_id=, deletes=)` builds the same rows for an
application's own route.

### Strict request primitives

Request models can reject misspelled fields and make collection/string limits
explicit without each application maintaining its own base class:

```python
from typing import Annotated, Any
from inator_backend_kit import (
    Name128,
    StrictRequestModel,
    bounded_collection,
    bounded_json,
)


class BulkUpdate(StrictRequestModel):
    name: Name128
    ids: Annotated[list[str], bounded_collection(min_length=1, max_length=500)]
    metadata: Annotated[dict[str, Any], bounded_json(max_bytes=64 * 1024)]
```

In a query, header, path, cookie or form parameter, put the FastAPI marker
inside the `Annotated` type: `q: Annotated[Name128, Query(description=...)]`
(or a bare `q: Name128`). FastAPI drops every other `Annotated` item when the
marker is the default, so `q: Name128 = Query()` had no length cap and took
NUL, and `day: BoundedDate = Query()` reached day arithmetic unchecked.
`setup_inator_app` refuses that spelling with a `RuntimeError` naming the
route and parameter: at setup for the routes registered so far, at startup
for the rest. `inator_backend_kit.request_parameters.find_dropped_parameter_metadata(app)`
lists them for a test.

Every `bounded_string` (and so `Name128`, `Tag64`, `Host256`, `Notes20000`)
refuses text no database can store: NUL, which PostgreSQL refuses in text and
JSON, and a lone surrogate half, which has no UTF-8 form. The refusal is a
422 item with the field's `loc` and the type `text_unstorable`, instead of a
500 from the database. `bounded_string(..., single_line=True)` also refuses a
control character (Tab, LF, CR, every other C0 control, DEL and C1) and the
Unicode line and paragraph separators, type `text_not_single_line`: use it for
names, titles and labels, which are shown and exported as one line. Notes,
descriptions and other multi-line text keep the default. The check runs after
`strip_whitespace`, so a trailing newline is stripped, not refused. Every
string and key inside a `bounded_json` value is checked the same way
(PostgreSQL's `jsonb` refuses `\u0000` too); an endpoint that keeps such a
value instead passes `bounded_json(..., storable=False)` and stores it
through `replace_unstorable_json`:

```python
class PlaceIn(StrictRequestModel):
    name: Annotated[str, bounded_string(min_length=1, max_length=200, strip_whitespace=True, single_line=True)]
    notes: Annotated[str, bounded_string(max_length=20_000)]
```

`storable_text(single_line=...)` is the same check as Pydantic metadata for a
string bounded some other way, and `validate_storable_text(value,
single_line=...)` is the plain function (it raises a `ValueError`). Input that
must be kept rather than refused, such as an imported file or device
telemetry, goes through `replace_unstorable_text(value, replacement="\ufffd")`
or, for a JSON value, `replace_unstorable_json` (a mapping key with such a
character is dropped with its value). The kit's own text fields use the
single-line policy: the profile fields of `PATCH /auth/me` and registration,
the API token name, the invite note and the sign-in username (after its
spaces are trimmed). The registration invite code refuses only NUL, because
the route trims a pasted code's spaces and line break itself. A refusal on
the sign-in and registration forms is FastAPI's validation list, as for a
length limit.

`normalize_domain`, `validate_http_url` and `validate_optional_http_url`
provide non-networking boundary validation. URL validation rejects embedded
credentials and control characters; outbound clients remain responsible for
DNS/IP policy, redirect handling and response-size limits.

## Single sign-on (OpenID Connect)

`inator_backend_kit.oidc` (the `oidc` extra: `inator-backend-kit[oidc]`) adds
"Sign in with …" for any OpenID Connect provider, Authentik first. The
application adds one table (`oidc_identities`, from `UUIDv7OidcIdentityMixin`
or `IntegerUserOidcIdentityMixin`) and passes
`oidc=oidc_config_from_env(OidcIdentity)` to `create_auth_bundle`. Everything
else comes from the environment and is read-only on the admin page:

| variable | meaning |
|---|---|
| `OIDC_ISSUER` | the provider's issuer URL (`https://`, exactly as its discovery names it) |
| `OIDC_CLIENT_ID` | the client ID at the provider |
| `OIDC_CLIENT_SECRET` | the client secret; unset makes a public PKCE client; never stored or returned |
| `OIDC_BUTTON_LABEL` | the provider's name on the button, "Sign in with <label>" (default `SSO`) |
| `OIDC_ENABLED`, `OIDC_AUTO_REGISTER`, `PASSWORD_LOGIN` | on/off switches: SSO (on once configured), accounts on first sign-in (off), instance password sign-in (on) |
| `PASSWORD_LOGIN_BREAK_GLASS` | emergency only, off by default: admins may use their password while `PASSWORD_LOGIN=off` |
| `OIDC_SYNC_PICTURE` | on by default: the ID token's `picture` becomes the account avatar unless the user uploaded one (needs `OidcIdentityPictureMixin` and `create_auth_bundle(avatar_model=)`) |
| `OIDC_PICTURE_ALLOW_HTTP`, `OIDC_PICTURE_ALLOWED_NETWORKS` | development only / a provider on the LAN: where a picture may be fetched from besides public `https` hosts |

ID tokens must be signed with RS*, PS*, ES* or EdDSA (HS* and `none` are
refused), so the Authentik provider needs a signing key. Setup steps, the
lockout guard, usernames and the provider's picture: [docs/oidc.md](docs/oidc.md).

## Date and time preferences

`inator_backend_kit.preferences` keeps each account's date format (Auto /
Named / Dotted / ISO), clock (Auto / 24h / 12h), first day of the week (Auto /
Mon / Sun / Sat) and time zone (Auto = the browser's, or an IANA name) on the
server: `PATCH /auth/preferences`, `preferences` in `/auth/me`
(`preferences_me_extra`), and `DateTimeFormatter`, which writes dates as that
account wants them. `Notifier(..., preferences_model=)` writes the dates a
notification names (`notify(..., dates=)`) in each recipient's format and
zone, so the inbox, push and ntfy say the same. The browser half is the UI
kit's Settings → Account → Preferences. Adopting it, the migration and the
template specs: [docs/preferences.md](docs/preferences.md).

## Web Push notifications

`inator_backend_kit.push` (the `push` extra: `inator-backend-kit[push]`) lets
a PWA show, replace and withdraw notifications on its users' devices. The
browser half is the UI kit (1.24.0+, its `docs/push.md`): the service worker
`inatorPushServiceWorker()` from `@inator/ui-kit/vite` writes as `/sw.js`,
and `registerPushServiceWorker`, `usePushNotifications` and
`PushNotificationsRow` from `@inator/ui-kit/v2`.

### Keys

The VAPID key pair is installation state: each subscription is bound to the
public key it was made with, so a new key strands every stored subscription
until the browser subscribes again (the UI kit does this on its own when it
sees the served key change). The kit keeps it for the installation:

- `ensure_vapid_key_file()`, called once at the API's start before the app is
  imported (the entrypoint's `start_application`, next to `get_keyring()`),
  creates `web-push-vapid.key` beside `DATA_ENCRYPTION_KEYRING_FILE` (on the
  `data-secrets` volume, backed up with the keyring) unless it exists: mode
  0600, written to a temporary file and hard-linked into place, never
  rewritten. `WEB_PUSH_VAPID_KEY_FILE` names another path. It refuses to start
  when no variable names a file or the file cannot be made.
- `vapid_config_for_installation()` reads it. `WEB_PUSH_VAPID_PRIVATE_KEY`
  (and `WEB_PUSH_VAPID_SUBJECT`) win when set; the subject defaults to
  `BROWSER_SESSION_PUBLIC_ORIGIN` (`mailto:push@localhost.localdomain` off
  https). With no key at all (a local run, the OpenAPI export) the process
  signs with a key of its own and logs a warning: push stays on, its
  subscriptions renew against the next key.

Nothing prints or logs the private key; an empty or malformed one refuses to start
naming the variable, never the key. Back up the key file with the keyring.
`python -m inator_backend_kit.push vapid-public-key` prints the public key
the routes serve (never the private one, never creates one).

The older env-only path stays: `vapid_config_from_env()` reads
`WEB_PUSH_VAPID_PRIVATE_KEY` (the raw 32-byte P-256 key, base64url, as
`web-push generate-vapid-keys` prints it too) and `WEB_PUSH_VAPID_SUBJECT`;
neither set is `None`. `python -m inator_backend_kit.push generate-vapid-keys
--subject mailto:ops@example.org` prints a new pair as environment lines.

### Wiring

```python
from inator_backend_kit.push import (
    IntegerPushSubscriptionMixin,
    ensure_vapid_key_file,
    push_for_installation,
)


class PushSubscription(Base, IntegerPushSubscriptionMixin):  # or UUIDv7PushSubscriptionMixin
    __tablename__ = "push_subscriptions"  # the app writes the Alembic migration


# scripts/entrypoint.py, before the app is imported:
ensure_vapid_key_file()

# the app: key, store and sender (an async_sessionmaker, or a callable a test can repoint)
push = push_for_installation(async_session, PushSubscription)
api.include_router(push.router(get_current_user, test_body="Coffee news for this device."))
# shutdown: await push.aclose()   (the notifications wiring below does it for you)
```

`push.vapid`, `push.store` and `push.sender` are the parts
(`PushRouterConfig` + `create_push_router`, `SqlAlchemyPushSubscriptionStore`
and `PushSender` stay public for an application that wires them itself).

The routes, all for the signed-in user:

| route | answers |
|---|---|
| `GET /push/vapid-public-key` | `{"public_key": "<base64url>"}`, the browser's `applicationServerKey` |
| `POST /push/subscribe` | 204; body is `PushSubscription.toJSON()`. 422 `push_subscription_invalid` for an endpoint that is not HTTPS at a known push service, or malformed keys |
| `POST /push/unsubscribe` | 204; body `{"endpoint"}`. Forgets the endpoint only if it is the caller's; idempotent |
| `POST /push/test` | with a `sender`: a test notification to the device whose `{"endpoint"}` it is given (the browser the page runs in), `{"delivered", "failed"}`; 404 `push_device_not_found` when the endpoint is not the caller's; 6 a minute per client. Without a body (a UI kit before 2.15.0) every device of the caller |
| `GET /push/devices` | the caller's devices, newest first: `id`, `name`, `created_at`, `last_sent_at`, `endpoint_sha256` (never the endpoint or the keys) |
| `PATCH /push/devices/{id}` | body `{"name"}` (trimmed, one line, 1–64 characters, else 422): the renamed device |
| `DELETE /push/devices/{id}` | 204; stops sending to the device whether or not it is online |
| `POST /push/devices/{id}/test` | with a `sender`: a test notification to that device alone, as `POST /push/test` |

The device routes are mounted for a store that keeps devices
(`PushDeviceStore`; the reference store does), and every one of them answers
404 `push_device_not_found` for a device that is not the caller's, another
user's included.

A device is named at subscribe time: the UI kit sends what the browser makes
of itself (`"name": "Chrome · Android"`), and the store keeps it only while
the device has no name, so the user's rename survives the page re-sending its
subscription. `last_sent_at` moves when the push service takes a notification
for the device (`send` and `replace`, not `withdraw`). The page finds its own
row by hashing the endpoint it holds (SHA-256, hex, `endpoint_sha256`).

A device removed from the list keeps only its endpoint's digest
(`removed_at` set, endpoint and keys blanked). The page on that device
re-sends its subscription with `"resume": true` on its next visit, and that
one is refused once with 409 `push_subscription_removed`: the UI kit then
drops the browser's subscription, so the device stays off. Turning
notifications on there again (a subscribe without `resume`) adds it as a new
device. A subscription forgotten any other way (sign out everywhere, a
pruned endpoint) still comes back on the page's next visit. Removed devices
do not count against `max_per_user`.

An endpoint belongs to one user: subscribing an endpoint another user had
moves it (the device now signs in as someone else). The reference store keeps
at most 10 subscriptions a user (`max_per_user=`) and forgets the least
recently saved. An application with its own persistence implements
`PushSubscriptionStore` (`save`, `remove`, `for_user`, `prune`; each its own
transaction) instead, and `PushDeviceStore` (`save_device`, `devices`,
`rename_device`, `remove_device`, `mark_sent`) for the device routes.

The mixins' table, from 2.9.0, also has three nullable columns for the
device list. An application on an older kit adds them in a migration before
it moves to 2.9.0 (the head-schema check compares them):

```python
op.add_column("push_subscriptions", sa.Column("name", sa.String(64), nullable=True))
op.add_column("push_subscriptions", sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True))
op.add_column("push_subscriptions", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True))
```

When a session ends: pass the model to `create_auth_bundle(...,
push_subscription_model=PushSubscription)` (or `AuthConfig` and
`AdminConfig`). Then disabling an account, "sign out everywhere"
(`POST /auth/revoke-all`) and a password reset forget every subscription of
the account in their own transaction, so a disabled or signed-out device is
sent nothing. A password change keeps them (the browser it is made in stays
signed in), and so does a plain sign-out: nothing tells which subscription is
that browser's, so the page unsubscribes before it signs out if it should
stop. A browser that signs in again is subscribed again by the UI kit's
`usePushNotifications` on its next load. Without the option every
subscription outlives these actions.

### Sending

```python
await push.send(user.id, "Coffee is ready", "Lungo, 110 ml",
                tag="coffee", url="/coffee", ttl=600, urgency="high")
await push.replace(user.id, "coffee", "Coffee is getting cold")  # same tag, no new alert
await push.withdraw(user.id, "coffee")  # closes it where the platform allows
```

`send(user_id, title, body, *, tag, data, ttl, urgency, url, icon, badge,
renotify, require_interaction, silent)` goes to every subscription of the
user. It makes one HTTP request per device (up to 10 s each, 8 at a time):
call `send`, `replace` and `withdraw` after the command's transaction has
committed, or from an outbox worker, never inside a unit of work or under its
row locks. A tag replaces the visible notification with the same tag; `send`
alerts again (`renotify`), `replace` does not. `url` is a path on the app's
origin that a click opens or focuses; `data` is free JSON for the app's own
service-worker code. The whole message must fit one push record
(`MAX_PAYLOAD_BYTES`, 3993 bytes of JSON) or `PushPayloadTooLarge` is raised
before anything is sent. A tagged message also carries a `Topic` header, so
while a device is offline the push service keeps only the newest message of
that tag: a withdraw that overtakes an undelivered "coffee is ready" replaces
it there.

Each call returns a `PushReport` with one `PushResult(host, outcome, status,
retry_after)` per subscription. `delivered`; `gone` (404/410: the
subscription was pruned from the store); `failed` (network, 429, 5xx, 403
from a key mismatch: kept, `retry_after` when the service sent one);
`refused` (a stored endpoint outside the allowed push services: not dialled);
`skipped` (see below). One device's failure, even an unexpected exception,
is that device's `failed` result: the report always comes back for the
others. Payloads are encrypted per subscription (RFC 8291,
`aes128gcm`, with `http-ece`) and signed with the VAPID key (RFC 8292). The
sender never follows a redirect (also with a `client=` of the application's)
and dials only `PUSH_SERVICE_HOSTS` (FCM, Mozilla, WNS, Apple; `allowed_hosts=`
to change it). A subscription whose `p256dh` is not a point on P-256 is
refused at subscribe and pruned at send. Logs name the push service host and
the status, never the endpoint path, the keys or the token; the kit also
strips the path from httpx's own log line of every request the sender makes.

### What each platform does

| platform | show / replace by tag | withdraw |
|---|---|---|
| Android (Chrome, Edge, Firefox, Samsung Internet) | yes | yes |
| desktop Chrome, Edge, Firefox | yes | yes |
| Safari on macOS 13+ | yes | not sent |
| iOS / iPadOS 16.4+ | only for the app added to the Home Screen; permission must be asked from a tap | not sent |
| iOS in a Safari tab, older iOS | no Web Push at all | — |

Safari (macOS and iOS) revokes the permission of a site whose push shows
nothing, so a withdraw is not sent to Apple endpoints (`skipped`); replace the
notification with the same tag instead ("Coffee was taken"). Pass
`withdraw_to_silent_intolerant=True` to send it anyway. Chrome tolerates an
occasional push that leaves no notification on screen; when a site does it
often, Chrome shows its own "This site has been updated in the background".
Withdraw is for the notification that became wrong, not a routine message.

## Notifications (inbox, preferences, outbox)

`inator_backend_kit.notifications` stores what an application tells its
users and delivers it. The bell and Settings → Notifications are the UI kit's
`NotificationBell` and `NotificationPreferences` (`@inator/ui-kit` 2.1.0,
ui-kit #311).

**Provisional** until Thinginator3000 (thinginator3000#342), the first
application, runs it with that UI kit release: the module may change in a
minor release until then.

```python
from inator_backend_kit.notifications import (
    Channel, DeliveryWorker, EventRegistry, NotificationEvent, NotificationTables,
    Notifier, NotificationsRouterConfig, create_notifications_router,
    NotificationMixin, NotificationDeliveryMixin, NotificationPreferenceMixin,
    NotificationSettingsMixin,
)

class Notification(NotificationMixin, Base): __tablename__ = "notifications"
class NotificationDelivery(NotificationDeliveryMixin, Base): __tablename__ = "notification_deliveries"
class NotificationPreference(NotificationPreferenceMixin, Base): __tablename__ = "notification_preferences"
class NotificationSettings(NotificationSettingsMixin, Base): __tablename__ = "notification_settings"

EVENTS = EventRegistry([
    NotificationEvent("maintenance.due", "Maintenance due",
                      defaults={Channel.INBOX: True, Channel.PUSH: False}),
])
notifier = Notifier(EVENTS, NotificationTables(Notification, NotificationDelivery,
                    NotificationPreference, NotificationSettings),
                    available=(Channel.INBOX, Channel.PUSH))  # PUSH only with VAPID keys

# In a producer, inside its own transaction (an outbox):
await notifier.notify(db, user_id=user.id, event="maintenance.due", title="Oil · Car",
                      body="Due today", url="/things/1", dedupe_key=f"due:{entry.id}:{day}")

app.include_router(create_notifications_router(NotificationsRouterConfig(
    notifier=notifier, get_db=get_db, get_current_user=get_current_user)), prefix="/api")
# Periodic jobs: DeliveryWorker(notifier, sessionmaker, push_sender, ntfy=ntfy).run_once
# (every 10 s) and notifier.prune (daily). When a membership ends:
# await notifier.forget(db, user.id, workspace.id).
```

`notifications_for_installation` wires the rest from what the installation
has (inbox always, push with `push=`, ntfy unless `ntfy=False`, its sender
from `ntfy_sender_from_env()`: `NTFY_ALLOWED_NETWORKS`,
`NTFY_BLOCKED_NETWORKS`, links to `BROWSER_SESSION_PUBLIC_ORIGIN`):

```python
push = push_for_installation(async_session, PushSubscription)
notifications = notifications_for_installation(EVENTS, TABLES, async_session, push=push)
notifier = notifications.notifier  # for the producers

api.include_router(notifications.router(get_db, get_current_user))
api.include_router(push.router(get_current_user, test_body="..."))

# lifespan: the delivery worker (every 10 s) and the daily prune
await workers.start({**app_jobs, **notifications.periodic_jobs()})
...
await workers.stop()
await notifications.aclose()  # closes the push and ntfy senders' clients
```

A migration creates the four tables as the mixins define them;
`notification_preferences` is keyed `(user_id, event, channel)`, in that
order, which the head-schema check compares. An application that created
`notifications` before 2.13.0 adds `withdrawn_at` in a migration:

```python
op.add_column("notifications", sa.Column("withdrawn_at", sa.DateTime(timezone=True), nullable=True))
```

**ntfy** (the `ntfy` extra) delivers to the [ntfy](https://ntfy.sh) phone app,
which needs no installed PWA. Each user brings their own topic: a topic URL
(`https://ntfy.sh/<random>` or their own server, `https://ntfy.example.com/things`)
and, for a server with access control, an access token. The deployment sets
nothing; a user without a topic URL simply gets no ntfy:

```python
from inator_backend_kit.notifications import NtfySender, ntfy_policy_from_env

# at start-up: a bad NTFY_* entry fails here, naming the variable
ntfy = NtfySender(ntfy_policy_from_env(), public_origin=session_cfg.public_origin)
notifier = Notifier(EVENTS, tables, available=(Channel.INBOX, Channel.PUSH, Channel.NTFY))
create_notifications_router(NotificationsRouterConfig(..., ntfy=ntfy))
# DeliveryWorker(notifier, sessionmaker, push_sender, ntfy=ntfy)
```

`GET /notifications/preferences` answers `ntfy: {url, token_set}` (null for an
application without ntfy); `PUT` takes `ntfy: {url, token}`: `url` null or
empty turns ntfy off and removes the token; `token` null removes it, a string
replaces it; either left out keeps what is saved. A URL on another server than the
saved one drops a kept token, so one server's token never reaches another.
No route answers the token; the model keeps it in `ntfy_token`, plain text
unless the application names `__ntfy_token_type__ = EncryptedText(...)`.
`POST /notifications/ntfy/test` publishes a test message to the saved topic
(6 a minute per client, `{"sent": bool, "error": str | null}`; 409
`notification.ntfy_not_set` without a topic URL).

A topic URL is refused (400 `notification.invalid_ntfy`) unless it is
`https://<host>[:port][/prefix]/<topic>` with ntfy's topic characters, at
most 512 characters, with no user name, query or fragment. A user chose
where the backend connects, so the URL goes through an
`OutboundTargetPolicy`: on save without DNS, and before each publish, where
the name is resolved once, every address judged and one of those addresses
dialled (the certificate and `Host` still name the host). The sender's own
client ignores the host's proxy variables, which would dial something else. Loopback,
private, link-local and metadata addresses are refused; the operator opens a
self-hosted server on the LAN with the environment `ntfy_policy_from_env()`
reads, and only an IP address so opened may use plain http (a name needs https):

| Variable | Meaning |
|---|---|
| `NTFY_ALLOWED_NETWORKS` | CIDRs or addresses, comma- or semicolon-separated, accepted besides the public addresses whatever their class. Loopback only when `127.0.0.0/8` or `::1` is listed; cloud metadata never. |
| `NTFY_BLOCKED_NETWORKS` | refused whatever else says, public addresses included |
| `NTFY_NAT64_NETWORKS` | the deployment's own NAT64 prefixes (RFC 6052 lengths), judged by the IPv4 address they carry; `64:ff9b::/96` and `64:ff9b:1::/48` always are |

Unset or blank, they leave the default: public addresses only. For a home
LAN whose ntfy listens on `192.168.1.50`:

```env
NTFY_ALLOWED_NETWORKS=192.168.1.0/24
# keep the router's admin page out of reach
NTFY_BLOCKED_NETWORKS=192.168.1.1/32
```

and a user saves `http://192.168.1.50/things`. Inside a container, loopback
is the container itself, not the host: reach a server on the Docker host by
its LAN address. Do not list the Docker network the database lives on. A publish answered 2xx
is `sent`; 429, 5xx or no connection is retried; any other answer, a redirect
(never followed) or a refused address is `failed` at once. The reason stored
names the status or the host only, never the topic or the token. A topic on
a public server is readable by whoever knows its name: Settings →
Notifications offers a random 24-character one.

- **Dedupe**: `(user_id, dedupe_key)` is unique; telling the same thing again
  stores nothing and queues nothing.
- **Preferences**: no row means the event's default; a choice equal to the
  default deletes its row, any other is one upsert (two saves at once both
  land). An event with every channel off stores nothing; inbox off but push
  or ntfy on stores the row already read, as the delivery's source: the bell
  never counts it, and its list shows it among the read ones (a record of
  what was sent).
- **Routes**: each makes one call to the `Notifier`, whose commands
  (`set_read`, `mark_all_read`, `save_preferences`) own their transaction and
  build the answer before the commit. Refusals are `NotificationError` codes
  the routes render themselves (`NOTIFICATION_ERROR_CATALOG`): 404
  `notification.not_found` (another account's looks the same), 400
  `notification.unknown_event` / `unknown_channel` / `invalid_quiet_hours` /
  `invalid_cursor`.
- **Delivery**: one `notification_deliveries` row per notification × channel,
  leased (60 s), 8 attempts with 30 s·2ⁿ backoff up to an hour; delivered →
  `sent`, no devices → `skipped`, every push service failing → retried, a push
  a day late → `skipped` (`stale`). A channel turned off after queueing is
  skipped. A row whose attempts are spent ends `failed`, whether the sender
  kept failing, raised, or the worker died holding its last lease.
- **Quiet hours**: `from`–`to` on the user's zone (may wrap midnight). A push
  queued inside waits for the end; quiet hours set after queueing delay it
  without spending an attempt. The inbox is never held. The preferences
  answer `quiet_hours.active_until` (when the window holding push and ntfy
  now ends, null outside one) and `next_start` (when the next begins, null
  without a window), UTC, by the same rule (`quiet_until`,
  `next_quiet_start`) at the `Notifier`'s `clock`: a page can say "Paused
  until 08:00" and look again at either instant.
  With `preferences_model` the window is on the user's Preferences zone
  (chosen, else their browser's; `preferred_time_zone`), the zone saved with
  it only the fallback, and `quiet_hours.time_zone` answers the zone the
  window is actually held by. Without it, the saved zone.
- **Push lifetime**: `NotificationEvent(..., push_ttl=900, push_urgency="high")`
  sends each push of the event with that urgency and with what is left of
  that Web Push TTL since the notification (an hour and `normal` without
  them); a push still queued once `push_ttl` has passed (held by quiet hours,
  retried) is skipped as `stale`, like any push a day late. `push_ttl=0` is
  "now or never": a TTL of 0 whenever it goes.
- **Links**: `url` is a path on the application's origin only.
- **Withdraw**: `await notifier.withdraw(session, user_id=user, tag=tag)`, in
  the caller's transaction like `notify`, takes back the user's notifications
  with that tag that became wrong (an alarm that cleared). Each stays in the
  inbox with `withdrawn_at` set (the routes answer it) and read, so the bell
  stops counting it. A push the devices showed goes out again as
  `PushSender.withdraw` (the platform table above says where that closes it),
  at once, whatever the quiet hours, its age or the user's choices; a push or
  ntfy message not sent yet is never sent (`skipped`, `withdrawn`). ntfy
  cannot take a message back. A newer notification with the same tag that
  still stands and whose push was shown keeps it: the old one's withdraw is
  not sent (it was replaced on the devices already); a newer push still
  queued (quiet hours) does not stop it, and one another replica showed
  while the withdraw was on its way is shown again after it (a newer push
  still on its way to the push service when the withdraw lands is the one
  order no lock covers: with several replicas it can be closed with the old
  one). A push in flight while it is withdrawn is still taken back: the worker locks the notification before it
  closes the push, as `withdraw` does before it requeues it. A withdraw the
  push services keep refusing is retried like a send and, its attempts
  spent, closed still `sent` with the error. `prune` keeps the push row of a
  tagged notification that stands (an alarm left for weeks can still be
  withdrawn) until the notification itself goes.
- **Retention** (`prune`): read rows after 90 days, unread after 180, at most
  500 per user; closed delivery rows after 14 days, but the shown push of a
  tagged notification that stands (it may still be withdrawn).
- **Leaving a workspace**: `forget(user, workspace)` deletes what the user was
  told about it and its queued deliveries.
- **Secrets**: the VAPID key (`push`) lives in the installation's key file
  beside the keyring (or `WEB_PUSH_VAPID_PRIVATE_KEY`). A user's ntfy
  token is the one secret in the tables (`notification_settings.ntfy_token`),
  write-only over HTTP and sealed where the application has a keyring.

### Daily notices

Once a day, at the time each account picks (09:00 until it picks one) on
its Preferences zone's clock, the application tells it what each of its
workspaces has for that day: a digest to its devices, dated entries to the
inbox. The kit owns the clock and the once-a-day guarantee; the application
owns `tell`, what to say for one (account, workspace, day).

```python
from inator_backend_kit.notifications import (
    DailyNotices, DailyNoticeSettingsMixin, DailyNoticeStateMixin,
)

class DailyNoticeSettings(DailyNoticeSettingsMixin, Base):   # user_id, send_at
    __tablename__ = "daily_notice_settings"

class DailyNoticeState(DailyNoticeStateMixin, Base):         # user_id, workspace_id, last_sent_on
    __tablename__ = "daily_notice_state"

async def tell(db, notifier, *, user_id, workspace_id, name, day, today, instant) -> bool:
    # notifier.notify(db, ...) for what the workspace has; dedupe keys on `day`.
    return digest_was_told

daily = DailyNotices(
    tell,
    settings=DailyNoticeSettings,
    state=DailyNoticeState,
    users=User,                    # `disabled_at`, when it has one, skips the account
    workspaces=Workspace,          # id, name
    memberships=WorkspaceMembership,
    prefilter=None,                # optional: async (db, *, workspace_id, today) -> bool
    default_time_zone="Europe/Kyiv",
)
notifications = notifications_for_installation(
    EVENTS, TABLES, get_session(), push=push, preferences_model=UserPreferences, daily=daily,
)
# notifications.periodic_jobs() now holds "daily-notices" (DAILY_JOB, every 300 s).
```

- **The look** (`DailyNotices.run`, the job): every account that is not
  disabled whose time has come today on its zone's clock. The zone is the
  one chosen in Preferences, else the one its browser reported, else the
  zone saved with its quiet hours where a window is set, else
  `default_time_zone` (the ladder of quiet hours and a notification's
  dates, with its own bottom); a name the server cannot
  read is passed over
  (`preferences.preferred_time_zone`, `account_time_zone`). A time in the
  day's last minutes still tells that day from the looks up to two
  intervals after it (the late look); a day missed beyond that is not
  caught up. A workspace already told that day is skipped (no claim, no
  `prefilter`) until the next.
- **Once**: per workspace the account is a member of (and `prefilter`
  passes), one transaction claims the (account, workspace, day) in the
  state table and runs `tell`: a restart or a second replica never tells a
  day twice, and a `tell` that raises stores neither its notifications nor
  the claim (it is logged; the next look tries again). One workspace's
  failure does not keep the others from being told.
- `tell` gets `day` (the day claimed: dedupe keys) and `today` (the
  account's date at the look, the next day after midnight: what is due
  now), the workspace's `name` and the look's `instant`.
- **Settings → Notifications**: the preferences answer
  `daily: {send_at, time_zone}` (null without daily notices; the UI kit's
  "Time of the day's notices" row, `@inator/ui-kit` 2.52.0 (ui-kit #410),
  shows only then) and take
  `daily: {send_at: "07:30"}` (seconds dropped;
  `notification.daily_unavailable` without daily notices).
- **Tables**: the mixins' columns are Thinginator's
  `maintenance_digest_settings (user_id, send_at)` and
  `maintenance_notice_state (user_id, workspace_id, last_sent_on)`, so
  tables of that shape map onto them as they are, extra columns and all.

## Testing helpers

`inator_backend_kit.testing` (the `testing` extra: pytest, httpx,
aiosqlite) gives tests the database behaviour production has and one
PostgreSQL switch:

- `sqlite_test_engine(path)` / `sqlite_test_sync_engine(path)`: a SQLite file
  with `PRAGMA foreign_keys=ON` on every connection, like the application's
  engine. Use a file under `tmp_path`, not `:memory:` (SQLAlchemy 2.1
  invalidates a cancelled connection, and an in-memory database goes with it).
- `INATOR_TEST_POSTGRES_URL` is the one variable that enables PostgreSQL
  tests. Any driver works; a URL without one (`postgresql://…`) gets
  asyncpg, since SQLAlchemy's own default, psycopg 3, is installed nowhere
  in the fleet. With `pytest_plugins = ["inator_backend_kit.testing"]` in
  `conftest.py`, the `postgres_url` fixture skips without it, and
  `postgres_database` gives each test an empty scratch database, dropped
  afterwards. `INATOR_TEST_POSTGRES_REQUIRED=1` in CI turns a missing URL into
  a failure instead of a silent skip. Scratch databases fold case beyond
  ASCII even on a server initialised with the `C` locale
  (`create_test_database` recreates them from `template0` with `C.UTF-8`
  there), so `lower()` tests mean the same thing as in production.
- `postgres_schema_database`: a scratch database of the test's own that
  already holds the application's schema and no rows. The schema is built
  once per session (per xdist worker) into a template; each test gets a
  copy (`CREATE DATABASE ... TEMPLATE`, a block copy instead of every
  `CREATE TABLE` again), so rows and schema changes a test leaves never
  reach the next. Name the builder in `conftest.py`:

  ```python
  @pytest.fixture(scope="session")
  def postgres_schema_builder():
      import app.models  # every table on Base.metadata
      return metadata_schema_builder(Base.metadata)
  ```

  A builder is any `callable(database_url)`; one that runs
  `migrate_test_database(url, "alembic.ini")` gives copies of the Alembic
  head instead. `postgres_database` is a copy of an empty template in the
  same way. Scratch databases are dropped on a thread of their own (at most
  8 waiting, the rest when the session ends): `DROP DATABASE` waits for a
  checkpoint, and tests no longer wait for it. `postgres_test_databases`
  (`ScratchDatabases`) gives a test more databases or another template
  (`create(build, key=...)`).
- `postgres_migrated_database`: the application's Alembic head, migrated once
  per session (not `create_all`, so model/migration drift shows), and put
  back before every test to what the migrations left: tables emptied with
  `TRUNCATE`, the rows the migrations inserted restored, sequences reset;
  the application's own triggers (an append-only table's `BEFORE TRUNCATE`
  guard, INSERT triggers on seeded tables) are off during the reset.
  Code under test may commit, open its own engines and run concurrent
  connections. Name the configuration in `conftest.py`:

  ```python
  pytest_plugins = ["inator_backend_kit.testing"]

  @pytest.fixture(scope="session")
  def postgres_alembic_config():
      return Path(__file__).parents[1] / "alembic.ini"
  ```

  Migrations run on the connection handed to `run_alembic_env` (sync driver
  `psycopg2`, as `AlembicMigrationRuntime` uses). A connection a test leaves
  inside a transaction makes the next reset fail after 10 s with that reason.
- `asgi_client(app, origin=...)`: an `httpx.AsyncClient` on the app in
  process that sends the `Origin` browser sessions require;
  `await sign_in(client, username, password)` returns the `Authorization`
  header (the refresh cookie stays in the client).

`inator_backend_kit.error_catalog_testing` (no extra) keeps the HTTP error
catalog complete. `make_application_error_handler` answers the generic 500
for a code missing from the catalog or registered under another kind, so an
`UnavailableError` the app forgot to register reaches the client as a 500
without `Retry-After`, not a 503.
`assert_application_error_catalog_complete("app", ERROR_CATALOG)` imports
every module of the package, reads the codes it passes to `ApplicationError`
classes (call sites, subclass `__init__`s, factories that forward a `code`
parameter, module-level constants) and fails naming each `file:line` that
would answer 500, including codes it cannot read statically. It does not see
a class called through a name that is not a module global (`cls(...)` in a
classmethod, `type(self)(...)`, a local alias). The test needs the
environment the app's settings read at import (`DATABASE_URL` and the like);
`exclude_modules=[...]` skips modules that still cannot be imported;
`find_raised_application_errors` and
`find_application_error_catalog_problems` return the same data unasserted.

## IANA timezones and local calendar ranges

Timezone names are validated strictly and known legacy names are canonicalized
(`Europe/Kiev` becomes `Europe/Kyiv`). Local boundary helpers construct local
midnights before converting them to UTC, so a DST transition naturally yields
a 23- or 25-hour day:

```python
from datetime import date
from typing import Annotated
from fastapi import Query
from inator_backend_kit import (
    IanaTimezoneName,
    canonical_timezone_name,
    local_day_utc_bounds,
    local_month_utc_bounds,
    local_year_utc_bounds,
)

timezone_name = canonical_timezone_name("Europe/Kiev")


# FastAPI/Pydantic validation and canonicalization without an app-local wrapper.
async def report(
    timezone_name: Annotated[
        IanaTimezoneName,
        Query(alias="time_zone"),
    ] = "UTC",
): ...


day_since, day_until = local_day_utc_bounds(
    date(2026, 3, 29),
    timezone_name,
)
month_since, month_until = local_month_utc_bounds(
    2026,
    3,
    timezone_name,
)
year_since, year_until = local_year_utc_bounds(2026, timezone_name)
```

All ranges are half-open `[since, until)` and return timezone-aware UTC
datetimes. The runtime dependency includes the IANA `tzdata` distribution, so
valid browser timezone names remain resolvable in slim containers without a
complete operating-system timezone database. Use `IanaTimezoneName` at
Pydantic/FastAPI boundaries for the standard HTTP 422 contract; lower-level
callers can translate `InvalidTimezoneError`/calendar `ValueError` into a
custom error shape when needed.

### Timezone names that reach PostgreSQL

`canonical_timezone_name` (and so `IanaTimezoneName`) rejects zone files that
are not locations even when Python can load them: `localtime` (the host's own
zone), `posixrules`, `Factory` and the `posix/` and `right/` trees.
PostgreSQL builds on their own tzdata (the alpine images) refuse `localtime`,
so `timezone(:name, ...)` with it was a 500; builds on the system tzdata (the
Debian images) accept `localtime`, `posixrules` and `Factory` and list them
in `pg_timezone_names`, so `known_names` below does not keep them out.

The server's tzdata can also be older than the `tzdata` package: PostgreSQL
16.2 does not know `America/Coyhaique`. Before a name goes into SQL, check it
against the server's own list, loaded once:

```python
from inator_backend_kit import canonical_timezone_name, postgres_timezone_names

async with engine.connect() as connection:          # at startup
    DATABASE_TIMEZONES = await postgres_timezone_names(connection)

time_zone = canonical_timezone_name(value, known_names=DATABASE_TIMEZONES)
```

A name outside `known_names` raises `InvalidTimezoneError` like any other
invalid name.

### Bounded dates and instants from users

`datetime` reaches from year 1 to 9999, and converting a value at either
end to another offset raises `OverflowError`: `as_utc` of
`0001-01-01T00:00:00+01:00` or the local date of `9999-12-31T23:00:00Z` in
Kyiv. Inside a request that is a 500 for client input. Type user-supplied
fields with the bounded types instead, and such values are a 422:

```python
from inator_backend_kit import BoundedAwareDatetime, BoundedDate, BoundedDatetime


class WatchIn(BaseModel):
    watched_at: BoundedDatetime | None = None      # naive counts as UTC
    watched_on: BoundedDate | None = None
    recorded_at: BoundedAwareDatetime | None = None  # offset required
```

The bounds are one day inside the representable range:
`BOUNDED_DATETIME_MIN`/`BOUNDED_DATETIME_MAX` (0001-01-02 00:00 to
9999-12-30 23:59:59.999999 UTC) and `BOUNDED_DATE_MIN`/`BOUNDED_DATE_MAX`.
An accepted value converts to any UTC offset, and `local_day_utc_bounds`
works for any accepted day. The JSON schema is the plain `date-time`/`date`
one, so adopting the types does not change the OpenAPI contract. Tighter,
product-specific ranges (for example "not after tomorrow") stay in the
application. `require_bounded_datetime` and `require_bounded_date` are the
same checks for values that do not pass through Pydantic.

## Entity IDs and UUIDv7

Existing `AuthUserMixin` and `InviteCodeMixin` remain integer-based. New
applications can use their UUID variants without changing JWT subject parsing.
Workspaces always use UUIDv7 IDs, independently of the user ID type:

```python
from sqlalchemy.orm import DeclarativeBase
from inator_backend_kit import (
    UUIDv7AuthUserMixin,
    UUIDv7ApiTokenMixin,
    UUIDv7UserWorkspaceMixin,
    UUIDv7WorkspaceMembershipMixin,
    UUIDv7PrimaryKeyMixin,
    WorkspaceOwnedMixin,
    UUIDv7ActorAuditMixin,
)


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class ApiToken(UUIDv7ApiTokenMixin, Base):
    __tablename__ = "api_tokens"


class Workspace(UUIDv7UserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class WorkspaceMembership(UUIDv7WorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class Note(
    UUIDv7PrimaryKeyMixin,
    WorkspaceOwnedMixin,
    UUIDv7ActorAuditMixin,
    Base,
):
    __tablename__ = "notes"
```

`uuid7()` is Python 3.14's native RFC 9562 implementation. It embeds a 48-bit
Unix-millisecond timestamp and uses the standard library's counter to preserve
monotonic ordering within a millisecond, without requiring a PostgreSQL
extension. SQLAlchemy's portable `Uuid(as_uuid=True)` type stores UUID objects
natively where the database supports them.

JWT subjects are strings by specification. The auth dependencies now infer
whether `User.id` is an integer or UUID and parse the subject accordingly. For
a custom SQLAlchemy ID type, pass an explicit `id_parser` to
`make_get_current_user`, `AuthConfig`, or `create_backend_dependencies`.

The kit never changes an existing database column. Migrating an application
from integer IDs to UUIDv7 still requires an app-owned Alembic migration that
backfills new PK/FK columns and updates every referencing table.

Domain ownership is workspace-only. Use `WorkspaceOwnedMixin` together with
`workspace_owned_row_or_404`; user IDs identify actors and workspace members,
not owners of domain rows.

## Workspace ownership and request context

The kit models a real many-to-many relationship from the beginning. A
personal workspace uses the unique nullable `personal_owner_user_id` to make
provisioning idempotent; shared workspaces leave it `NULL` and use memberships
only. Applications may add `User.default_workspace_id`; the provisioner sets
and repairs it when present, and `/auth/me` honors it only while the user still
has membership. For an application that still has integer user IDs:

```python
from inator_backend_kit import (
    ApiTokenMixin,
    IntegerActorAuditMixin,
    IntegerDeletedByMixin,
    IntegerUserWorkspaceMixin,
    IntegerWorkspaceMembershipMixin,
    SoftDeleteMixin,
    WorkspaceOwnedMixin,
)


class Workspace(IntegerUserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class WorkspaceMembership(IntegerWorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class ApiToken(ApiTokenMixin, Base):
    __tablename__ = "api_tokens"  # user_id + immutable workspace_id scope


class HealthDocument(
    WorkspaceOwnedMixin,
    IntegerActorAuditMixin,
    IntegerDeletedByMixin,
    SoftDeleteMixin,
    Base,
):
    __tablename__ = "health_documents"
```

The application owns the Alembic migration, relationships, role check
constraint, and domain tables. Generic mixins intentionally expose scalar FKs
only; defining three automatic relationships to `users` would make joins
ambiguous. Actor columns are `created_by_id`, `updated_by_id`, and (only on
soft-deletable models) `deleted_by_id`. They are nullable with `ON DELETE SET
NULL` so account deletion or a system migration does not destroy domain data.
Normal request writes should always stamp them.

Wire personal provisioning, `/auth/me`, workspace listing, token management,
and domain dependencies as follows:

```python
from inator_backend_kit import (
    WorkspaceRole,
    create_auth_bundle,
    create_workspace_dependency_bundle,
    create_workspaces_router,
    make_require_workspace_roles,
)

workspaces = create_workspace_dependency_bundle(
    workspace_model=Workspace,
    membership_model=WorkspaceMembership,
    dependencies=deps,
)
get_writable_workspace = make_require_workspace_roles(
    workspaces.get_current_workspace,
    WorkspaceRole.OWNER,
    WorkspaceRole.EDITOR,
)

auth = create_auth_bundle(
    user_model=User,
    invite_model=InviteCode,
    token_model=ApiToken,
    dependencies=deps,
    token_prefix="health_",
    after_register_fn=workspaces.provision_personal_workspace,
    me_extra_fn=workspaces.workspace_me_extra,
    get_current_workspace=workspaces.get_jwt_workspace,  # token CRUD stays JWT-only
)
workspace_router = create_workspaces_router(workspaces.jwt_config)
# Include workspace_router from transport/http/workspaces.py through the
# application's one canonical router aggregator.
```

Profile PATCH fields are optional. By default only `avatar_url` and `email`
accept an explicit `null`; pass `nullable_profile_fields=` to customize that
set. Omitted fields are never overwritten. The shared schemas enforce the
auth mixin's database limits for `email` (255), `avatar_url` (2048), and
`locale` (16) before a write reaches the database.

`GET /auth/me` now includes `workspaces` and `default_workspace_id`. Domain
requests select their workspace with `X-Workspace-ID`. The resolver verifies
membership on every request. With exactly one membership the header may be
omitted; with several it returns `workspace_required`. API tokens carry one
immutable workspace scope: they may omit the header, while a supplied header
must match. Workspace state is intentionally not stored in a JWT.

The shared routers publish concrete response schemas for `/auth/me`, invites,
API tokens, and workspace listings. `create_auth_bundle()` derives the `/me`
model from `User.id`, `profile_fields`, and the response metadata attached by
`make_workspace_me_extra()`. Unknown fields from a custom `me_extra_fn` or
token `out_extra_fn` are still passed through, so adopting these schemas does
not filter an existing application response. Applications with a richer
documented projection can pass `me_response_model=`,
`invite_response_model=`, `token_response_model=`, or
`token_create_response_model=`. The corresponding low-level config objects
also expose response-model overrides.

Never accept `workspace_id` in an arbitrary domain request body. Use the
dependency context instead:

```python
@router.post("/notes")
async def create_note(
    payload: NoteIn,
    workspace: WorkspaceContext = Depends(get_writable_workspace),
    db: AsyncSession = Depends(get_db),
):
    note = stamp_created(
        Note(workspace_id=workspace.id, **payload.model_dump()),
        workspace.actor_id,
    )
    db.add(note)
    await db.commit()
    return note
```

For scalar application handlers, compose the authorization, transaction and
audit boundary once. Non-read methods require an owner or editor by default;
the handler never receives the ORM-backed workspace objects:

```python
get_operation_context = make_workspace_operation_dependency(
    get_current_workspace,
    get_db,
    close_authorization_transaction=True,
)

@router.post("/notes")
async def create_note(
    payload: NoteIn,
    context: OperationContext = Depends(get_operation_context),
):
    return await create_note_command(payload, context=context)
```

Pass a synchronous `project_operation(workspace) -> OperationContext` callback
for a bounded derived role while preserving the verified actor and workspace
identifiers, or an `audit_binder(db, operation)` callback for an
application-specific audit adapter. Projection and identity validation always
happen before the clean read transaction is released; audit binding always
happens afterward.

For applications that want a DB-level backstop around every ORM write, install
the shared audit guard once in the application's DB/audit module:

```python
from inator_backend_kit import (
    bind_audit_context,
    install_workspace_audit_guard,
)

_workspace_audit_guard = install_workspace_audit_guard()

# In the verified writable-workspace dependency:
bind_audit_context(
    db,
    actor_id=workspace.actor_id,
    workspace_id=workspace.id,
)
```

New workspace rows with no owner are assigned to the request workspace;
explicit cross-workspace writes and ownership changes are rejected.
`created_by_id`/`updated_by_id` are stamped when those mapped attributes exist.
Workspace immutability remains active for background sessions without a bound
actor, on changed and on deleted rows: a row whose `workspace_id` was changed
before `session.delete()` is refused. That is the invariant, not a guard on
deletes: a session the guard does not scope (no workspace, or no actor with
`scope_actorless_sessions` off) checks no other deleted row, so it can still
delete another workspace's row directly.

`WorkspaceAuditConfig` supports alternate field/info names, deliberately
global rows through `allow_unscoped`, and `prepare_row`/`validate_row` hooks.
Hooks receive an `AuditRowContext` containing the session, actor, workspace
and operation, so an application can retain parent-scope, soft-delete actor or
reference invariants without forking the common guard. Importing the kit alone
does not install a global SQLAlchemy listener. When adopting it, remove the
application's old `before_flush` listener in the same change to avoid duplicate
stamping and validation.

Two opt-in options make the guard read each row's parents: the rows its
loaded many-to-one relationships and foreign keys point at, pending rows in
the session first, then the database. Rows of tables without a workspace
column, and parents whose workspace is `NULL`, add nothing.

```python
_workspace_audit_guard = install_workspace_audit_guard(
    config=WorkspaceAuditConfig(
        follow_foreign_keys=True,
        single_workspace_fallback=True,
    ),
)
```

- `follow_foreign_keys`: a new or updated row whose parents are in another
  workspace is refused, including where the schema has no composite
  `(id, workspace_id)` foreign key. In a session without a bound request
  context (a background job), a new row with no workspace takes the one
  workspace its parents share, and parents in two workspaces are refused.
  Deleted rows are not checked, so a cross-linked row can still be removed.
- `single_workspace_fallback`: such a row whose parents name no workspace
  takes the only row of the table its workspace column references, and is
  refused when there are several.

With either option, an unbound new row that ends up without a workspace is
refused unless `allow_unscoped` accepts it.

A background job's session often carries a workspace and no actor: the
application sets `session.info[WORKSPACE_ID_INFO_KEY]` (or its
`workspace_info_key`) and nothing else. By default the guard treats such a
session as unbound, so it gets only the parent rules above: its new rows take
their parents' workspace rather than its own, and a row it writes or deletes
in another workspace is not refused. `scope_actorless_sessions=True` holds it
to its workspace exactly as a request session is held, without actor
stamping:

```python
_workspace_audit_guard = install_workspace_audit_guard(
    config=WorkspaceAuditConfig(
        follow_foreign_keys=True,
        single_workspace_fallback=True,
        scope_actorless_sessions=True,
    ),
)
```

- a new row with no workspace takes the session's, before any parent or
  single-workspace fallback is consulted;
- a new, changed or deleted row in another workspace is refused, and with
  `follow_foreign_keys` so is a new or changed row whose parents are in
  another workspace;
- no `created_by_id`/`updated_by_id` is written: there is no actor, so a
  changed row keeps the last actor a request recorded;
- `prepare_row` and `validate_row` run for these rows too, with
  `AuditRowContext.actor_id` `None`.

A session with neither key keeps the unbound rules either way. The statement
scope already treats a session with a workspace and no actor as scoped, so
with the option reads and writes agree on what such a session may touch.

### Workspace statement scope

The guard checks writes. To keep reads inside the request workspace as well,
install the statement scope once next to it:

```python
from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    install_workspace_statement_scope,
)

from .models import Base

_workspace_statement_scope = install_workspace_statement_scope(models=Base)
```

Every ORM SELECT, UPDATE and DELETE of a session with a bound workspace
(`bind_audit_context`, or `WorkspaceAuditConfig.workspace_info_key`) then
carries `<model>.workspace_id = <workspace>` for each mapped
`WorkspaceOwnedMixin` model (`WorkspaceAuditConfig(owned_mixin=...)`, passed
to both the scope and the audit guard, chooses another marker class; the
scope's own `owned_mixin=` may only repeat that marker):
`session.get`, joins, `aliased()` models, `selectinload`/`joinedload` and
lazy relationship loads, and bulk `update()`/`delete()`. A bulk UPDATE by
primary key (`session.execute(update(Model), [rows])`) takes no criterion;
with the audit guard installed it is refused when a row it names is another
workspace's, and `insert().from_select()` must take its workspace column
from an ORM workspace column of an owned model (not a subquery's, a CTE's, a
union's, a Core table's or one of a model without the mixin) or the
session's workspace. `session.get` is
scoped when it reaches the database; a row already in the identity map (for
example from an `include_all_workspaces` read) is returned as is, and its lazy
relationship loads are scoped to the session workspace. A session without a
workspace is not scoped. A deliberate cross-workspace statement says so:

```python
select(Job).execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
```

The criterion is `workspace_id = <workspace>`, so rows with a `NULL`
workspace (global rows) are hidden too; keep such models out of the scope
with the config's `owned_mixin`. Core statements on a connection are not ORM statements
and are never scoped. The criteria are concrete expressions, not
SQLAlchemy's lambda form, so the scope also works in a Nuitka-compiled
backend.

#### Fail closed: `require_workspace`

By default the scope is fail-open: a session that never got a workspace
(a forgotten `bind_audit_context`, a use case called with a fresh session)
runs its statements unfiltered and sees every workspace. Opt in to make such
a statement raise instead:

```python
_workspace_statement_scope = install_workspace_statement_scope(
    models=Base,
    require_workspace=True,
)
```

In a session with no workspace, any ORM statement the bound scope would have
filtered (a SELECT, `session.get`, a lazy or eager load, a bulk `update()` or
`delete()`) raises `UnscopedWorkspaceStatementError` before it reaches the
database. The scope sees owned entities the ORM resolves: `select(Model)`,
`select(Model.column)`, `.exists()` on such a select, joins, subqueries and
aliases of them. A bare Core `exists()` or column expression that names no
ORM entity is not seen, in a bound session or an unbound one. Statements that touch only models outside the scope (users,
workspaces, memberships, invites, API tokens, global tables) run as before,
so authentication and personal-workspace provisioning need nothing. Flush
writes (`session.add`, attribute changes) are not statements; the audit guard
covers those.

Code that reads across workspaces on purpose says so, per statement or per
session:

```python
from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    declare_all_workspaces,
)

# one statement
select(Transaction).execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})

# a whole session: maintenance scripts, cross-workspace jobs
async with session_factory() as db:
    declare_all_workspaces(db, reason="repair_fx_rates: every workspace")
    ...
```

`declare_all_workspaces` requires a non-empty reason (kept in
`session.info[ALL_WORKSPACES_INFO_KEY]`) and refuses a session that already
has a workspace; a bound workspace always wins over a declaration, and
`clear_audit_context` removes both. Prefer binding the workspace a background
job works for (`session.info[WORKSPACE_ID_INFO_KEY]`, with the guard's
`scope_actorless_sessions`) over a declaration: a declaration lifts the scope
for every statement of that session.

Adopting it: turn it on, run the full test suite, and fix each raise. A raise
in a test that calls a use case with a session it never bound is a harness
gap (bind the session as the request dependency does); a raise in a script or
job is a cross-workspace read to declare or to bind.

#### Testing isolation

`inator_backend_kit.workspace_testing` holds checks for the application's
own test suite. The scope filters only `WorkspaceOwnedMixin` models, so a
new table that has a `workspace_id` column and forgets the mixin is silently
unscoped. One test keeps that from happening:

```python
from inator_backend_kit.workspace_testing import find_unscoped_workspace_tables

from db.base import Base


def test_every_workspace_table_is_scoped_or_declared_global():
    assert find_unscoped_workspace_tables(
        Base,
        global_tables={
            "workspace_memberships": "kit auth model; the resolver checks it",
            "api_tokens": "kit auth model; bound to its user",
            "release_canary_identities": "canary infrastructure",
        },
    ) == []
```

Every table in the metadata with the workspace column (`workspace_field=`)
must be mapped only by subclasses of the owned mixin (`owned_mixin=`) or be
named with a non-empty reason. Core tables without a model are reported too:
the scope never filters them. A declaration that names a missing table, or a
table that is scoped after all, is reported as stale.

The scope covers ORM statements only; a raw SQL report, a Core query or a
membership lookup can still leak. `run_cross_workspace_probes` checks the
HTTP surface instead. The test seeds two workspaces, A and B, where B holds a
twin of every entity a route can name, and gives the runner the app's OpenAPI
document, a client for each workspace and B's ids keyed by parameter name:

```python
from inator_backend_kit.workspace_testing import (
    BodyVariants,
    asgi_probe_client,
    run_cross_workspace_probes,
)


async def test_workspace_a_cannot_reach_workspace_b(two_workspaces):
    a, b = two_workspaces  # tokens, workspace ids and B's seeded rows
    report = await run_cross_workspace_probes(
        app.openapi(),
        client_a=asgi_probe_client(app, headers=a.headers),
        client_b=asgi_probe_client(app, headers=b.headers),
        # Each side's ids by name: {"envelope_id": wallet, "transaction_id":
        # tx, "category_id": food, "from_envelope_id": wallet,
        # "to_envelope_id": wallet2, "target_envelope_id": wallet2, ...}
        foreign_ids=b.ids,
        own_ids=a.ids,
        shared_values={"year": "2026", "month": "2026-09"},
        foreign_markers=["B wallet", "B food", "B person"],
        bodies={
            "POST /api/transactions": BodyVariants(
                lambda ids: {"type": "expense", "amount": "1",
                             "from_envelope_id": ids["from_envelope_id"],
                             "category_id": ids["category_id"]},
                lambda ids: {"type": "transfer", "amount": "1",
                             "from_envelope_id": ids["from_envelope_id"],
                             "to_envelope_id": ids["to_envelope_id"]},
            ),
            "POST /api/envelopes/{envelope_id}/merge":
                lambda ids: {"target_envelope_id": ids["target_envelope_id"]},
        },
        excluded={"GET /api/users/{username}": "covered by test_user_lookup"},
    )
    report.assert_clean()
```

What it checks, each failure as one line of the report:

- **Every id route is probed.** A path parameter, a required query
  parameter or a JSON body field ending in `_id` with no value in
  `foreign_ids` or `shared_values` fails unless the route is in `excluded`
  with a reason. Optional query parameters named in `foreign_ids` (filters
  such as `?envelope_id=`) are probed too, and so is every body field named
  there, at any depth of the request schema (`$ref`, `allOf`/`anyOf`/`oneOf`
  and array items followed). Put a body field that holds no workspace id
  (`external_id`) in `shared_values`; only its name is read.
- **B's id looks like no id at all.** As A, the request with B's id must
  answer 400, 403, 404 or 422 (`refusal_statuses=`; 400 is how many apps
  refuse an unknown id in a body), and the same status and body
  as the request with an id that never existed (the ids replaced by
  placeholders, then `normalize=`). A filter that answers 200 with B's
  totals, or a 403 that confirms B's id exists, fails here even though no B
  name appears.
- **With `own_ids`, each id is probed alone.** A route with several ids
  (merge A's envelope into B's) is called once per id with the others set to
  A's. Without them all ids are B's, and the first lookup can hide a leak in
  the second.
- **The probe is real.** For GET routes B must get a 2xx with its own ids,
  every marker must appear in some response B gets, and so must every
  foreign id a probe sends (or B read by it with a 2xx); otherwise a typo,
  or a stale id only write routes take, would pass as isolation: A's 404
  for it equals the 404 for a never-existing id.
- **Lists carry no B data.** Every GET route without ids (lists, reports,
  dashboards, search) answers A below 500 and with no B marker. A sum over B
  carries no marker; aggregates still need the app's own tests.
- **A's writes change nothing of B's.** B's GET responses are compared
  before and after the probes, which catches a handler that writes first and
  answers 404 after.
- **Bodies.** A route with a required body, or with an id field in its body,
  needs one in `bodies` (a value, or a callable that receives the request's
  ids), since a 422 for a missing body proves nothing. A body carries an id
  when it changes with `ids[name]`, and every id field of the schema must be
  carried by some body. A body may also carry an id in a free-form field
  (`{"ref": ids["item_id"]}`), beside its schema's id fields or without any:
  every name in `foreign_ids` is tried, and one it carries is probed like a
  body id. A body for a route where nothing carries an id is reported. When
  the valid shape depends on a field (an expense names a category and no
  target wallet, a transfer the reverse), give `BodyVariants(expense,
  transfer, ...)`: each variant is probed with the ids it carries, so every
  request can be valid. A body id is a required id: A's request with B's id
  must be refused, and with `own_ids` it is varied alone like a path id (A's
  envelope merged into B's). A body field ending in `_id` or `_ids`, or named
  `ids`, is an id field; `thing_ids` carries `thing_id`, so a body
  `{"thing_ids": []}` is reported until it sends `[ids["thing_id"]]`.
  Non-GET routes with no id anywhere and no entry in `bodies` are not
  called; the report names them in `unprobed`, and `assert_clean()` fails
  until each is excluded with a reason ("takes no id" is one).
- **A's own request succeeds.** A refusal proves nothing when the request
  would be refused anyway (an invalid body, a referenced row that cannot be
  deleted, a gate that refuses every write). After the probes and B's
  snapshot, every write route and body variant is sent once more with A's
  own ids and must answer 2xx; DELETEs go last. A write whose ids are not
  all in `own_ids` is reported, since it has no such control. The controls
  change A's rows: give a route that consumes what another needs (a merge
  deletes its source) ids of its own.
- **One name, two entities.** When a field means another entity on one
  route (`parent_id` is a category on one route and a bucket on another),
  `route_ids={"POST /api/envelopes": RouteIds(foreign={...}, own={...})}`
  replaces those names for that route only.

The runner sends real writes with B's ids: give it a database of its own.
`asgi_probe_client` calls the ASGI app in process with no HTTP library; any
`async (ProbeRequest) -> ProbeResponse` callable works instead. An exception
the app raises after Starlette has sent its 500 gives that 500, so a check
that only the database enforces (a composite foreign key) is reported as
`A got 500` and as telling B's id from an absent one, rather than crashing
the test. Ids default
to fresh UUIDv7 strings for the never-existing variant; pass `absent_id=`
for integer ids.

##### How to adopt the probe

1. **Two workspaces, twin rows.** A fixture signs in two users in two
   workspaces and seeds, through the API or the application's own commands,
   one row of every entity a route can name in each: a person and a
   partner, a family, an event, a place, a source, a photo, a link. Give
   B's rows names that appear nowhere else (`"GivenBbb"`, `"TownBbb"`):
   they are the `foreign_markers`.
2. **Ids by parameter name.** Build `foreign_ids` from B's rows and
   `own_ids` from A's, keyed by every name the OpenAPI document uses for an
   id: path parameters, query parameters and body fields alike
   (`person_id`, `partner1_id`, `into`, `focus`). A name that means another
   entity on one route goes into `route_ids` for that route.
3. **Run it once with no bodies and no exclusions.** The report names every
   route it cannot probe yet and why: a missing id, a required body, a
   multipart upload. Answer each: a body in `bodies` (with `BodyVariants`
   where the valid shape depends on a field), a value in `shared_values`
   for a parameter that is no workspace id, or an entry in `excluded` with
   a reason (auth routes, uploads covered by their own tests).
4. **Give the write controls their own rows.** Every write route is called
   once more with A's own ids and must succeed. A control that deletes or
   merges consumes its row, and a later control that needs the same row
   fails with A's own ids. Seed a fresh row per control instead:

   ```python
   async def fresh_own_ids(route_key: str) -> dict[str, str]:
       if route_key.startswith("DELETE /api/people/") or route_key.endswith("/merge"):
           person = await seed_person(a, "Fresh")
           return {"person_id": person.id}
       return {}

   report = await run_cross_workspace_probes(..., fresh_own_ids=fresh_own_ids)
   ```

   The function gets the route key before each write control (once per
   body variant), may be sync or async, and the ids it returns replace A's
   for that control only. The probes themselves keep using `own_ids`.
5. **`report.assert_clean()`**, on SQLite and, where the suite has one, on
   the PostgreSQL leg. Then a new route without a filter, or a new id field
   in a body, turns the test red until it is probed or excluded with a
   reason.

##### Twin tenants

A probe cannot see a list route that forgot its filter while the neighbour's
workspace is empty, or a lookup by a natural key (a login, a slug) that finds
the neighbour's row; and a route that writes first and answers 404 afterwards
passes a status check. `inator_backend_kit.workspace_twin_testing` holds the
parts of a route test that does see them. **Deprecated since 0.25.0, removed
in 3.0** (no application adopted it; importing it warns):

```python
from inator_backend_kit.workspace_testing import ProbeRequest, asgi_probe_client
from inator_backend_kit.workspace_twin_testing import (
    foreign_request_problems,
    read_snapshot,
    seed_twin_tenants,
    workspace_row_snapshot,
)

READS = ["/api/accounts", "/api/accounts/by-login/spare@example.test", "/api/reports/dashboard"]


async def seed_tenant(username: str) -> Tenant:
    # Registers the user and fills the workspace. The same logins, names and
    # URLs on every call: only the user name differs.
    ...


async def test_what_a_reads_ignores_the_twin(app):
    a = await seed_tenant("tenant-a")
    client = asgi_probe_client(app, headers=a.headers)
    before = await read_snapshot(client, READS)
    await seed_tenant("tenant-b")
    assert await read_snapshot(client, READS) == before


async def test_a_cannot_touch_b(app, session_factory):
    tenants = await seed_twin_tenants(seed_tenant)

    async def rows_of_b():
        async with session_factory() as session:
            return await workspace_row_snapshot(
                session, Base.metadata, tenants.b.workspace_id
            )

    assert await foreign_request_problems(
        asgi_probe_client(app, headers=tenants.a.headers),
        [
            ProbeRequest("DELETE", f"/api/accounts/{tenants.b.account}"),
            ProbeRequest("POST", "/api/accounts/batch", json_body={"ids": [tenants.b.account]}),
        ],
        rows_of_neighbour=rows_of_b,
    ) == []
```

- `seed_twin_tenants(seed, only_b=...)` calls one factory for both tenants,
  so their natural keys collide: a query without its filter returns the
  neighbour's row, or two rows, instead of the empty list that hides the
  bug. `only_b` adds rows A has no twin of. The helper cannot check that
  the keys collide: a factory that derives a login or a title from the user
  name seeds two workspaces that share nothing, and the tests are green and
  see no leak.
- `read_snapshot` records what each read answers, by method, URL and JSON
  body, and raises on any status but 200. `snapshot_differences(before,
  after)` names what changed.
- `workspace_row_snapshot` returns every column of every row that names the
  workspace, for each table of the metadata that has a `workspace_id`
  column. The workspace's own row (the `workspaces` table) is not among
  them.
- `foreign_request_problems` sends A's requests that name B's rows: each
  must answer one of `refusals` (default 404) and leave B's rows as they
  were. It returns one line per problem, and refuses a neighbour whose
  first snapshot holds no rows (a snapshot of the wrong workspace would
  report that nothing changed).

The route walk with a neighbour's ids stays `run_cross_workspace_probes`;
the two complement each other.

##### Measuring it: the filter sweep

`python -m inator_backend_kit.workspace_filter_sweep` answers "would a test
notice if this query lost its workspace filter?" for every filter. It
rewrites each `<x>.workspace_id == <value>` comparison, one at a time, to a
condition that is always true (the column compared with itself, which holds
in a query and on loaded values alike), runs pytest, and restores the file.
An ownership check written `<x>.workspace_id != <value>`, the guard after a
lookup by primary key, is removed the same way: it never refuses.

```
cd backend
python -m inator_backend_kit.workspace_filter_sweep app \
    --allow tests/workspace-filter-sweep.toml -- tests/test_workspace_isolation.py
```

A mutant the tests kill is a protected filter. A survivor is either a real
gap or an equivalent mutant (a second filter on a join, a primary-key lookup
after an ownership check); the second kind goes into the allow-list with its
reason:

```toml
[[equivalent]]
mutant = "app/infrastructure/mail.py::load_account::Account.workspace_id == workspace_id"
reason = "primary-key lookup after the ownership check above"
```

The command exits 1 on a survivor that is not listed, and on a listed
mutant that is gone or is killed now, so the list cannot outlive its
reasons; 2, with one `error:` line, when the run could not start or proved
nothing: a path, source file or allow-list that cannot be read, no filter
to remove (a wrong directory or column name), or tests that fail before any
is removed. `--list`
prints the keys without running anything. A mutant's key is its file,
enclosing function and text (`#2` on the second equal filter of a
function), not its line. Filters written as `.in_(...)`,
`filter_by(workspace_id=...)` or inside a SQL string (one that holds a SQL
keyword or is handed to `text()`) are printed as "not swept"; a fragment
such as `" AND workspace_id = :w"` in a plain string is not recognised.

It runs the suite once per filter (Mail: 69 filters), so it is an audit
tool for a release or a refactoring of the queries, not a CI step. It edits
source files in place and restores each one, also on Ctrl-C, SIGTERM and
SIGHUP (a closed terminal, `timeout`); nothing restores after SIGKILL. A
hang-up the command was started to ignore (`nohup`) stays ignored. Run
it on a clean checkout, where `git diff` would show a file left behind,
never while other work uses the same tree.

Most applications read these settings from the environment;
`engine_config_from_env()` is that reader, with both timeouts **on**:

| Variable | Default | |
| --- | --- | --- |
| `DB_POOL_SIZE` | 20 | at least 1 |
| `DB_MAX_OVERFLOW` | 10 | at least 0 |
| `DB_STATEMENT_TIMEOUT_SECONDS` | 60 | `0` leaves the server's setting |
| `DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` | 300 | `0` leaves the server's setting |

A malformed value refuses to start, naming the variable. An application
whose own defaults differ passes them, keyed by the `EngineConfig` field;
the environment still overrides each one, and `None` for a timeout leaves
the server's setting:

```python
engine_config = engine_config_from_env(
    defaults={
        "pool_size": 5,
        "max_overflow": 5,
        "statement_timeout_seconds": 30,
        "idle_in_transaction_session_timeout_seconds": 60,
    }
)
```

A key other than these four, or a default `EngineConfig` would refuse,
raises at import. Keyword arguments
(`engine_config_from_env(pool_recycle_seconds=600)`) are passed to
`EngineConfig` last and win over the environment.

A PostgreSQL URL may carry libpq's TLS options, as hosted databases write
them (`?sslmode=require`), and the migrations read the same URL the same way.
`verify-ca` and `verify-full` need a root certificate the process can read:
`sslrootcert=/path`, `PGSSLROOTCERT`, `~/.postgresql/root.crt`, or
`sslmode=verify-full&sslrootcert=system` for the system's authorities.
Without one they do not connect. `channel_binding=require` is refused:
asyncpg has none.

### Settings from the environment

`inator_backend_kit.env` is the kit's one spelling for application settings:
`env_bool(name, default)` (1/0, true/false, yes/no, on/off, any case),
`env_int(name, default, minimum=, maximum=)`, `env_seconds(name, default,
minimum=, maximum=)` and `required_env(name, hint)`. An unset variable takes
the default; a set but blank or malformed one raises `RuntimeError` naming the
variable, so a typo in a compose file does not quietly fall back. Each takes
`environ=` for tests.

## Cursor pagination

Define a codec per endpoint and sort. Its namespace, sort, version and key
types prevent a cursor from another listing from being accepted silently:

```python
from datetime import date
from fastapi import Depends
from sqlalchemy import select
from inator_backend_kit import (
    CursorCodec,
    apply_keyset,
    build_counted_cursor_page,
    build_cursor_page,
    cursor_error_responses,
    make_page_size_dependency,
)

panel_cursor = CursorCodec(
    namespace="labs.panels",
    sort="panel_date_desc",
    key_types=(date, int),  # switch int to UUID with the table migration
    version=1,
)
get_page_size = make_page_size_dependency(default=50, maximum=100)


@router.get("/panels", responses=cursor_error_responses())
async def list_panels(
    cursor: str | None = None,
    limit: int = Depends(get_page_size),
    db: AsyncSession = Depends(get_db),
):
    values = panel_cursor.decode(cursor) if cursor else None
    statement = apply_keyset(
        select(LabPanel),
        columns=(LabPanel.panel_date, LabPanel.id),
        values=values,
        direction="desc",
        page_size=limit,
    )
    rows = (await db.execute(statement)).scalars().all()
    return build_cursor_page(
        rows,
        page_size=limit,
        cursor_for=lambda row: panel_cursor.encode(row.panel_date, row.id),
    )
```

Supported cursor keys are timezone-aware `datetime`, `date`, `int`, `str` and
`UUID`. Values are tagged in compact URL-safe JSON. Pass `secret=` to
`CursorCodec` when cursors must also be tamper-evident: an unsigned cursor
is base64 JSON a user can edit. `decode` refuses a value no database binds
with `CursorShapeMismatch` (an int outside int64, text with NUL or a lone
surrogate, a datetime outside the kit's bounded range); pass `int_bits=32`
when an int key is compared with an `Integer` column, whose int32 range
PostgreSQL enforces, and `int_bits=None` when it is compared with a
`Numeric` expression (a total in cents) that may pass int64: the listing then
bounds the value itself. `encode` raises `ValueError` for an int its own
`decode` would refuse, so such a listing fails when it mints the cursor,
not with a 400 on the next page. Namespace, sort and version mismatches have distinct
error codes (below).

A listing whose pages depend on the request (a day, a list, a search, the
workspace) binds each cursor to it: pass the same `query=` mapping to
`encode` and `decode`. The cursor carries a fingerprint of the query, not
its values; a cursor used with other filters raises `CursorQueryMismatch`
(`cursor_query_mismatch`) instead of quietly continuing another listing.
Query values are JSON-like (sets too), `UUID`, `date` or `datetime` (an
aware one matches in any zone); key order does not matter.

```python
query = {"day": day, "list": list_id, "horizon": horizon_days}
after = timeline_cursor.decode(cursor, query=query) if cursor else None
next_cursor = timeline_cursor.encode(*position, query=query)
```

`keyset_predicate` uses SQLAlchemy bound expressions, not raw SQL. Null sort
keys are deliberately rejected; use an endpoint-specific non-null `coalesce`
expression so its ordering policy is explicit.

A cursor `decode` refuses (tampered, truncated, from another listing or an
older release) raises `CursorError`. `setup_inator_app` answers it with 400
`{"detail": {"code", "message"}}`, the code being the error's
(`invalid_cursor`, `cursor_namespace_mismatch`, `cursor_sort_mismatch`,
`cursor_version_mismatch`, `cursor_shape_mismatch`, `cursor_query_mismatch`);
the message never echoes
the cursor. A route needs no wrapper around `decode`. An application without
`setup_inator_app` installs `cursor_error_handler` for `CursorError` itself.
The route publishes that 400 with
`responses=cursor_error_responses(application_error_responses(...))`, or the
dependency that decodes the cursor declares `CURSOR_ERROR_RESPONSE`
(`declare_dependency_error_responses`); either merges the cursor codes into a
400 the route already documents.

Listings that need an exact filtered count can opt into
`CountedCursorPage` through `build_counted_cursor_page(..., total=...)`.
The endpoint remains responsible for its own `COUNT` query because joins,
distinct rows and grouping make count semantics and cost domain-specific:

```python
total = await count_filtered_panels(db) if cursor is None else None
return build_counted_cursor_page(
    rows,
    page_size=limit,
    cursor_for=lambda row: panel_cursor.encode(row.panel_date, row.id),
    total=total,
)
```

The builder never runs SQL or derives a total from the current page. A common
policy is to return the exact total on the first page and `null` on
continuations, while the client retains the first-page value. Use the base
`CursorPage`/`build_cursor_page` pair when a total is not worth its query cost;
its response shape remains `items`, `next_cursor` and `has_more`.

## Ownership, duplicate and lifecycle helpers

Application code that needs only to classify an expected write conflict can
remain transport-free:

```python
from inator_backend_kit.database_errors import is_unique_violation
```

The historical package-level and `persistence` imports remain compatible.
HTTP translation helpers stay in `persistence`.

```python
from inator_backend_kit import (
    archive_row,
    commit_or_409,
    ensure_archived,
    ensure_unreferenced,
    workspace_owned_row_or_404,
)

row = await workspace_owned_row_or_404(db, Marker, marker_id, workspace.id)
archive_row(row, actor_id=workspace.actor_id)
await db.commit()

# Permanent delete policy remains in the app/service.
ensure_archived(row)
ensure_unreferenced(alias_count, detail="Marker still has aliases")
await db.delete(row)
await db.commit()

# Use only around writes whose expected conflict is a unique constraint.
db.add(new_marker)
await commit_or_409(db, detail="Marker name already exists")
```

`workspace_owned_row_or_404` places ID and workspace in the same query, returning the same
404 for a missing row, a wrong owner, or an invalid ID. Duplicate helpers only
translate recognized unique violations (PostgreSQL `23505`, SQLite unique,
MySQL `1062`) and re-raise other integrity errors after rolling back. The kit
does not provide a generic CRUD router: applications retain their own domain
validation, archive policy and permanent-delete rules.

## Outbound targets (SSRF)

When a user decides where the backend connects (a proxy URL, a webhook, an
IMAP host), the backend can be pointed at its own loopback, the database next
to it, the LAN behind it or the cloud metadata endpoint. Even a failed dial
tells the caller something: closed, open and filtered ports fail differently,
which makes the endpoint a port scanner. `OutboundTargetPolicy` refuses those
targets.

```python
from inator_backend_kit import OutboundTargetPolicy, parse_networks

# composition root: the only place that reads the operator setting
proxy_targets = OutboundTargetPolicy(
    schemes=frozenset({"http", "https", "socks5"}),
    allowed_networks=parse_networks(os.environ.get("PROXY_ALLOWED_NETWORKS")),
)

# on write (no DNS): IP literals, numeric forms such as 127.1, localhost names
proxy_targets.require_url(body.proxy, code="proxies.url_refused", label="Proxy URL")

# right before the dial: also judges every address the name resolves to
await proxy_targets.require_resolved_url(proxy_url, code="mail.proxy_refused")
```

What it refuses, unless the policy says otherwise:

- loopback addresses unless an `allowed_networks` entry that is loopback
  itself covers them (`127.0.0.0/8` or part of it, `::1`; `0.0.0.0/0` does
  not); `localhost` / `*.localhost` names, always;
- the unspecified addresses `0.0.0.0` and `::` (a dial reaches the host
  itself), always;
- link-local, multicast and reserved addresses unless inside
  `allowed_networks`;
- private and special-purpose addresses (RFC 1918, CGNAT `100.64.0.0/10`,
  IPv6 unique-local, documentation ranges) unless `allow_private=True` or the
  address is inside `allowed_networks`;
- cloud metadata addresses (`METADATA_ADDRESSES`), even inside
  `allowed_networks`;
- anything inside `denied_networks`, which wins over everything else. An app
  that allows private targets passes `connected_networks()` here, so the
  containers next to it stay unreachable;
- schemes outside `schemes`, and ports outside `ports` when it is set. A URL
  without a port is judged by its scheme's default port.
- a host that is not ASCII. Python's resolver encodes names with IDNA 2003
  and HTTP clients with IDNA 2008, which disagree on some names (`ß`), so
  the check could look up another name than the one dialled. The `xn--`
  form means the same to both.

An IPv6 address that carries an IPv4 one is judged by the IPv4 address it
reaches: IPv4-mapped (`::ffff:a.b.c.d`) and NAT64 by that address alone, 6to4
(`2002::/16`) by both. On an IPv6-only host behind DNS64 every IPv4-only name
resolves into `64:ff9b::/96`, so `64:ff9b::7f00:1` is refused as the loopback
address the translator dials, also when an operator lists the prefix in
`allowed_networks`. `nat64_networks` (default `DEFAULT_NAT64_NETWORKS`:
`64:ff9b::/96` and the local-use block `64:ff9b:1::/48`) names the prefixes;
add the deployment's own translator prefix there. The longest matching prefix
decides where the IPv4 address sits (RFC 6052); in the local-use block without
a longer prefix every layout a carved prefix could use must pass. A NAT64
address also counts against an IPv6 `denied_networks` entry, so denying the
translator's prefix refuses everything behind it; an IPv4-mapped address never
leaves as IPv6 and is judged by its IPv4 address alone.

`outbound_policy_from_env(prefix)` builds a policy from
`<PREFIX>_ALLOWED_NETWORKS`, `<PREFIX>_BLOCKED_NETWORKS` and
`<PREFIX>_NAT64_NETWORKS` (blank or unset: none), raising `RuntimeError` that
names the variable for a bad entry; `ntfy_policy_from_env()` is it for `NTFY`.
A problem is a sentence that names the host and never the URL, because proxy
URLs carry credentials. It repeats an address the user typed, but for a name
only the kind of address it resolves to: telling an editor where `postgres`
lives would be the same leak as the port scan. `require_*` raise `InvalidInputError`
with the code the app passes, so the app's error catalog decides the status.

Check at both points. The write-time check gives the user an immediate answer
but cannot know what a name will resolve to later. The dial-time check
(`resolved_url_problem`, `resolved_host_problem`) resolves the name with the
system resolver or an injected `resolve(host, port)`. The client that dials
resolves the name again, so this narrows DNS rebinding rather than closing it:
a name with a zero TTL can answer a public address to the check and
`127.0.0.1` to the dial. A name that does not resolve is let through, and the
dial then fails with the client's usual error.

To close the window, dial the address that was checked. `checked_url` and
`checked_host` resolve once, judge every address and return a
`CheckedTarget`: `problem` (or `None`), the accepted `addresses` in the
resolver's order, and the `host` and `port` as written.
`require_checked_url` raises `InvalidInputError` like the other `require_*`.

```python
target = await proxy_targets.require_checked_url(
    proxy_url, code="mail.proxy_refused", label="Proxy"
)
if not target.addresses:
    raise ProxyUnreachable()      # the name did not resolve: never dial the name instead
address = str(target.addresses[0])
# a plain TCP endpoint (a proxy): connect to the address
connector = ProxyConnector(proxy_type=..., host=address, port=target.port, ...)
# a TLS endpoint: connect to the address, present the name
reader, writer = await asyncio.open_connection(
    address, target.port, ssl=context, server_hostname=target.host
)
```

The kit hands out addresses and leaves the dial to the client library: it has
no HTTP, SOCKS or IMAP dependency of its own. A typed IP address is its own
checked address, in the form the policy read it (`127.1` is refused as
`127.0.0.1`; `134744072` is dialled as `8.8.8.8`).

## API tokens

Long-lived bearer credentials for CLIs / scripts / integrations. Plaintext
is shown ONCE on create, then only a SHA-256 hash is stored. Hashing is
SHA-256 (not bcrypt) — tokens are long+random, so a KDF would just slow
the hot auth path; cf. GitHub PAT design.

Required `ApiToken` model fields:
- `id: int | UUID` (primary key)
- `user_id: int | UUID` (FK → users.id, same type as `User.id`)
- `workspace_id: UUID` (FK → workspaces.id; immutable token scope)
- `name: str`
- `prefix: str` (e.g. `mn_`)
- `last4: str` (for display)
- `token_hash: str` (SHA-256 hex, 64 chars)
- `created_at: datetime`
- `last_used_at: datetime | None`
- `expires_at: datetime | None`
- `revoked_at: datetime | None`

Wire it up:

```python
from inator_backend_kit import (
    TokensConfig,
    create_tokens_router,
    make_jwt_or_token_auth,
)
from db.models import ApiToken, User

# /tokens management — JWT-protected (only logged-in users manage their tokens)
app.include_router(
    create_tokens_router(
        TokensConfig(
            token_model=ApiToken,
            get_db=get_db,
            get_current_user=get_jwt_user,
            get_current_workspace=get_jwt_workspace,
            prefix="mn_",
            # GET /api/tokens/whoami, the ui-kit token quick start's request:
            # answered by an X-API-Token alone (get_user_or_token: below).
            get_token_user=get_user_or_token,
        ),
        prefix="/api/tokens",
    )
)

# Use this dep on data routes to accept either a JWT or X-API-Token header.
get_user_or_token = make_jwt_or_token_auth(
    user_model=User,
    token_model=ApiToken,
    get_db=get_db,
    security=SEC,
)
app.include_router(
    items.router,
    prefix="/api/items",
    dependencies=[Depends(get_user_or_token)],
)
```

`last_used_at` is updated at most once per 60s (configurable via
`touch_threshold_seconds`) to keep the hot path cheap.

A token acts in one workspace. `POST /tokens` mints it for the current
workspace (`X-Workspace-ID`, or the only membership), or, since 2.22.0, for
the one its `workspaceId` (`workspace_id`) names. When `get_current_workspace`
is a dependency the kit built all the way down (`make_get_current_workspace`,
optionally wrapped in `make_require_workspace_roles`), the named workspace passes exactly
the rule the current one does: a workspace the caller is not a member of
answers 404 `workspace_not_found`, the same as one that does not exist, and a
role the dependency refuses its 403 `workspace_read_only` (an application
whose viewers may not mint passes `make_require_workspace_roles(get_jwt_workspace,
"owner", "editor")`). A hand-written dependency gets no `workspaceId` field,
and neither does `make_require_workspace_roles` over a hand-written one (as in
dashinator3000 and netruninator3000, whose inner dependency binds the audit
context itself): the router then works as before.
The token then acts only there; `X-Workspace-ID` naming another workspace still
gets 403 `workspace_mismatch`.

`TokensConfig(every_workspace=True)` (`create_auth_bundle(token_every_workspace=True)`)
makes `GET /tokens` list, and `DELETE /tokens/{id}` revoke, the caller's
tokens in every workspace they are still a member of, each naming its
`workspace_id`; neither needs `X-Workspace-ID` then. A token of a workspace
the caller left is neither listed nor revocable there (the application's
membership removal deletes it, or should). They check membership only, not
the role rule of `get_current_workspace`: a viewer still sees, and can revoke,
a token they minted as an editor. It needs the same kit-built dependency as
`workspaceId`. Without it the list and revoke stay in the current workspace.

`expiresIn` on create is `"<n>d"`, `"<n>y"` or `"never"`; omitted, empty or
null means the 90-day default (since 1.16.0; before, empty or null meant
`"never"`). Only `"never"` mints a token that never expires.
Since 0.2.9 a zero lifetime (`"0d"`, which used to mint a token that
never expired) and one too large to represent get 400 `Invalid expires_in`
instead of a token or a 500.

Token create payloads never contain a workspace ID. The tokens router takes it
from the verified JWT workspace context, and list/revoke queries filter both
`user_id` and `workspace_id`. Domain API-token authentication stores the token
row on request-local state so `make_get_current_workspace` can enforce its
scope without changing the route's current-user type.

### Minting does not ask for the password

`POST /tokens` needs a signed-in session and nothing else: since 1.12.0 it
does not ask for the current password, because an account that signs in
through OIDC has none. The token itself is the control: it is shown once,
listed with its last use, revocable, and expires after `90d` unless the user
picks another lifetime.

Compatibility for one release line: `create_auth_bundle(...,
token_requires_password=...)` and `TokensConfig(require_current_password=...,
password_work_limiter=..., password_attempt_limiter=...)` are still accepted
and ignored, and so is a `currentPassword` an older UI kit (`requireCurrentPassword`)
still sends. All of them go in 3.0; drop them when you next touch the app.

The browser half is `@inator/ui-kit` 1.68.0 (ui-kit #254): its token
dialog asks for no password and ignores `requireCurrentPassword`. With an
older ui-kit, whose `SettingsTokensPage` defaults the prop to `true`, set
`:require-current-password="false"` until you upgrade; dropping the prop
there keeps the password field, which an OIDC account cannot fill.
`POST /auth/password` still needs the current password.

### Token scopes (opt-in)

A token handed to another service usually needs a slice of the API, not all
of it. With `create_auth_bundle(..., token_scopes=("measurements",))` (or
`TokensConfig(scopes=("measurements",))`) `POST /tokens` also takes
`scopes`, a non-empty list of `all` and the names the application offers
(default `["all"]`; anything else is FastAPI's 422, and the OpenAPI document
lists the names as an enum). `all` is always offered and wins over the
narrower names. List and create responses carry `scopes` as plain strings, so
a token minted under a name the application later drops still lists and can
be revoked.

The token model needs the column: add `ApiTokenScopesMixin` and a migration
for `api_tokens.scopes` (`VARCHAR(255) NULL`, no backfill). A row with
`NULL` scopes means `all`, so tokens minted before the column existed keep
reaching everything.

Routes enforce scopes themselves. In a dependency that depends on the auth
dependency, call `require_api_token_scope(request, *accepted)`: an API token
whose scopes include `all` or one of `accepted` passes; any other token gets
403 `api_token_scope_insufficient` (`API_TOKEN_SCOPE_INSUFFICIENT`). Browser
(JWT) requests pass untouched. Called before any authentication ran (a
router-level guard listed ahead of the auth dependency, for example) it
raises `RuntimeError` instead of letting every token through.
Declare `API_TOKEN_SCOPE_REFUSED` on that dependency
(`declare_dependency_error_responses`) so the 403 is in the OpenAPI
document. Put the check where every token-reachable route passes through
(a router-level workspace dependency, for example) and let only the routes
that accept a narrower scope name it, so a new route needs `all` unless it
says otherwise:

```python
async def get_app_workspace(request: Request, context=Depends(get_current_workspace)):
    require_api_token_scope(request)  # `all` only
    return context

async def get_sync_workspace(request: Request, context=Depends(get_current_workspace)):
    require_api_token_scope(request, "measurements")
    return context
```

From `@inator/ui-kit` 0.6.13 the token dialog (`CreateTokenModal`,
`TokenSettingsPanel`) lets the user pick a scope with its `scopeOptions`
prop.

## Keyed secret hashing

For bearer secrets whose hash should be useless without a key the database
never sees (agent credentials, live tickets), hash with a pepper instead of
`hash_token`. `hash_token` stays bare SHA-256: the API tokens every
application has already stored depend on it.

```python
from inator_backend_kit import generate_secret, hash_secret, pepper_from_env

AGENT_PEPPER = pepper_from_env("AGENT_CREDENTIAL_PEPPER")  # at startup

plaintext = generate_secret("sfa_")  # shown once
stored = hash_secret(
    plaintext,
    AGENT_PEPPER,
    pepper_name="AGENT_CREDENTIAL_PEPPER",
    domain="farm-agent-credential-v1",
)
```

- `hash_secret` is HMAC-SHA256 over `domain`, a NUL byte and the secret, keyed
  by the pepper, as lowercase hex. The format is fixed: it matches the
  Steaminator and Cheatinator copies byte for byte, so their stored hashes keep
  verifying. The domain keeps one kind of secret from passing as another under
  the same pepper; it must be ASCII without a NUL byte.
- `require_pepper` refuses a pepper shorter than `MIN_PEPPER_LENGTH` (32)
  characters. `hash_secret` and `pepper_from_env` both apply it, so a weak
  pepper fails at startup instead of on the first request.
- `pepper_from_env(name)` reads `name` and applies `require_pepper`. It has no
  fallback to another variable: keying these hashes with `JWT_SECRET` meant
  rotating the session secret silently invalidated every agent credential,
  which is why Steaminator and Cheatinator dropped that fallback.
- Changing a pepper invalidates every secret hashed with it.

## Encrypted application secrets

For secrets the application must read back (mailbox passwords, API keys,
proxy URLs), not bearer secrets it only verifies (those are hashed, see
above). AES-256-GCM with a fresh nonce per write; the key material lives in a
private keyring file, never in the database or the environment. Install the
`secrets` extra, which brings `cryptography`:

```toml
dependencies = ["inator-backend-kit[secrets]"]
```

One `SecretStorageFormat` per application fixes the stored format; changing
any of its fields for a database that already holds envelopes makes them
unreadable:

```python
from inator_backend_kit import (
    EncryptedText, KeyringFile, SecretStorageFormat, keyring_path_from_env,
)

STORAGE = SecretStorageFormat("steaminator:enc:v1:", lookup_key=True)
KEYRING = KeyringFile(keyring_path_from_env, STORAGE)  # reads nothing yet


class AppEncryptedText(EncryptedText):
    cache_ok = True

    def __init__(self, purpose: str) -> None:
        super().__init__(purpose, keyring=KEYRING.load)


class Proxy(Base):
    url: Mapped[str] = mapped_column(AppEncryptedText("proxies.url"))
    url_digest: Mapped[str] = mapped_column(String(64), unique=True)

# An equality lookup goes through a digest column, never the ciphertext:
KEYRING.load().lookup_digest(url, domain="steaminator:proxy-url:v1")
```

- **Envelope:** `<prefix><key id>:<urlsafe base64(nonce ‖ ciphertext ‖ tag)>`.
  The associated data is, by default, `<prefix><key id>:<purpose>`
  (`header_and_purpose`), so a value copied to another column, relabelled
  with another key id or given another prefix fails authentication.
  `associated_data=` replaces it with the application's own
  `(prefix, key id, purpose) -> bytes`. With Steaminator's and Mailinator's
  prefix the kit writes byte for byte what their own code writes and reads
  what they stored (golden vectors from their code in
  `tests/data/secret_storage_vectors.json`).
- **Keyring file:** JSON `{"version": 1, "active": id, "keys": {id: key}}`,
  keys 32 bytes in urlsafe base64, ids `[A-Za-z0-9_-]{1,64}`, at most 100.
  With `lookup_key=True` the document also carries `"lookup_key"` (and
  must); without it the field is refused, like any other unknown or
  duplicate field. `read_keyring` refuses a symlink, anything but a regular
  file (a FIFO without blocking), group or other permission bits (0600 and
  0400 pass) and a file over 64 KiB. No error names the path or shows a
  value; `SecretStorageError` messages are safe to log.
- **`Keyring`:** `encrypt(value, purpose)` uses the active key;
  `decrypt(value, purpose)` uses the key the envelope names and refuses
  plaintext, an unknown key, another purpose or prefix and any changed byte
  alike; `is_active(value)` says whether a value still needs re-encrypting;
  `lookup_digest(value, domain=...)` is HMAC-SHA256 of the domain, a NUL and
  the value under the lookup key, which never rotates.
- **`KeyringFile(locate, format)`** reads the file on first `load()` and pins
  it per path; restart every writer after changing the active key. `reset()`
  forgets it. `keyring_path_from_env()` reads `DATA_ENCRYPTION_KEYRING_FILE`
  (default `/app/data-secrets/keyring.json`, blank refused).
- **Key files:** `initialize_keyring_file` creates a missing keyring (0600,
  atomic, fsynced, under a `<name>.lock` file lock) and only validates an
  existing one, so a read-only secret mount works; `add_keyring_key` adds a
  new active key and keeps every old one.
- **`EncryptedText(purpose, keyring=...)`** stores the envelope in TEXT and
  keeps the str/None API; SQL NULL stays NULL, and comparing the column with
  a value raises.

Database operations work on `encrypted_columns(Base.metadata)`, a
`{table: {column: purpose}}` map; each table needs a single-column primary
key (`id`, or `user_id` as in the kit's `notification_settings`):

- `transform_secret_rows(connection, keyring, columns, legacy_plaintext=...,
  verify_only=..., check_cell=...)` encrypts pre-encryption plaintext (only
  the migration that knows the revision may say so), or authenticates every
  value and re-encrypts those not under the active key, 100 rows at a time
  inside the caller's transaction. `check_cell` is the application's own rule
  per cell (a lookup digest, a JSON shape): raise to refuse, return column
  values to write alongside.
- `lock_secret_tables` fences writers on PostgreSQL (`ACCESS EXCLUSIVE`,
  5 s lock timeout) for a rotation.
- `verify_keyring_sample` authenticates the first and the last non-NULL value
  of each column by the table's primary key: a cheap startup proof that the
  keyring belongs to this database.
- `encryption_revision_reached(connection, scripts, encryption_revision=...)`
  and `ensure_database_keyring(connection, scripts, path, format,
  encryption_revision=..., verify=...)` gate on the migration that encrypted
  the data: an existing keyring is verified once the database is past it; a
  missing one is created only for an empty database or one before it, and
  never for an encrypted, unstamped or unknown one, where a new key would
  strand the data. Call it under the migration advisory lock.
- `run_secret_storage_command(argv, keyring_path=..., storage_format=...,
  database_url=..., columns=...)` is the `add-key` / `reencrypt` / `verify`
  command (`--offline` required to write); a failure prints one fixed line,
  never a value, the URL or a driver error.

### When the keyring is lost: `secrets-reset`

Nobody can read an encrypted value without its keyring, and the application
refuses to start on such a database. If no copy of the keyring is left, the
way back is to erase the encrypted values, make a new keyring and enter them
again. An application describes its columns once:

```python
SECRETS_RESET = SecretsReset(                 # inator_backend_kit.secrets_reset
    app="Steaminator",
    command="docker compose run --rm app python -m scripts.secret_storage secrets-reset",
    words={
        "steam_accounts.refresh_token": SecretWords(
            what="Steam sessions", enter_again="sign each account in again"
        ),
        "proxies.url": SecretWords(
            what="proxy addresses",
            enter_again="an admin, under Proxies",
            delete_row="the proxy; accounts that used it have none",
        ),
    },
    untouched="accounts, farms and their history",
    encryption_revision=ENCRYPTION_REVISION,
    migration_config=lambda: create_migration_runtime().config,
)
```

and passes it on: `run_secret_storage_command(..., secrets_reset=SECRETS_RESET)`
adds the action, and `ensure_database_keyring(...,
reset_command=SECRETS_RESET.command)` names the command in the refusal at
start. A test asserts `SECRETS_RESET.problems(Base.metadata) == []`, so that a
new encrypted column gets its words when it is added.

The command

- lists every encrypted column in the application's words with the number of
  stored values, never a value; who enters them again; what stays;
- stops when the keyring still opens everything, and when it opens a part:
  `--erase-readable` is needed to erase a value that can still be read;
- asks the person to type `erase <app> secrets`. There is no `--yes`; a script
  gives `--confirm "erase <app> secrets"`. Without a terminal and without
  `--confirm` it only prints the list and exits 1. With nothing stored there
  is nothing to confirm;
- erases in one transaction under the migration lock. A column becomes NULL;
  one that cannot be empty needs `delete_row` (its row goes, and what the
  database deletes with it) or `refuse` (stop while a value is stored), and
  without a rule the command changes nothing;
- keeps the old file as `keyring.json.replaced-<UTC time>` and writes the new
  one before the database commits. A failure puts both back;
- refuses a keyring file that is there but not private or not readable, a
  directory that is not mounted, and a database of another version.

It exits 0 only when it did the reset. Every process of the application must
be stopped: one that still holds the old key would write with it. The command
knows only encrypted columns. A lookup digest of an erased value goes with
its row (`delete_row`), and a new keyring has a new lookup key; a status
column that says "connected" is the application's to correct.

## Two people edit one record

`inator_backend_kit.edit_conflicts` refuses the second save instead of
overwriting the first. The form keeps the `updated_at` it was opened with and
sends it back; the command compares it under a lock:

```python
person = await workspace_owned_row_or_error(..., for_update=True)
await refuse_if_changed(
    db, person, payload.seen_updated_at, actor_id=actor.user_id, user_model=User
)
...
mark_changed(person, actor.user_id)
```

`refuse_if_changed` raises `RecordChanged`, a `ConflictError` with the code
`record_changed` (put `RECORD_CHANGED` into the application's error catalog).
The page gets a 409 and can offer to reload without losing what was typed:

```json
{"detail": {"code": "record_changed", "message": "…", "params": {
  "changed_at": "2026-12-22T14:05:01.000250Z", "changed_by": "petro", "changed_by_you": false}}}
```

- `changed_by` needs the row's `updated_by_id` (`UUIDv7ActorAuditMixin`) and is
  null without it; `name_of=` picks another name than the username.
- Without the lock two saves can both pass. A lock on the whole workspace does
  as well as `for_update=True`.
- Send `updated_at` back as it came: a JavaScript `Date` drops microseconds,
  and then every save is a conflict.
- Call `mark_changed` for every edit of what the form shows, also when only
  rows of other tables change (a person's names, an event's participants).
- `None` (a script with an API token that sends no time) is not checked.

## Equipment

`inator_backend_kit.equipment` is the backend of an Equipment page: devices
reached through providers installed under an entry-point group the
application names. A provider declares a `ProviderManifest` (label, kind,
capabilities and its settings form as `ConfigField`s, some of them
`secret`) and optional `validate_config`, `redact_config` and
`test_connection` hooks. `create_equipment_router(EquipmentRouterConfig(...))`
serves list, create, update, delete, connection tests (saved and draft),
diagnostics and two server-sent event streams (diagnostics per device,
status of all devices) over the application's `EquipmentUnitOfWork`
(`EquipmentRecordMixin` + `equipment_unit_of_work_factory` for the usual
table; each command owns its transaction). Provisional until
fitnessinator3000 runs on it. Secret settings are stored apart, never answered or logged, kept
when an update leaves them blank, and masked in any message a provider
writes. The runtime publishes live state to an `EquipmentStateHub`. The
routes answer their refusals from `EQUIPMENT_ERROR_CATALOG` themselves,
whatever catalog the application installs. The contract, endpoints and wire shapes:
[docs/equipment.md](docs/equipment.md); ui-kit's v2 `Equipment*`
components render it.

## Agent credentials

A machine agent (Cheatinator's device agent, Steaminator's farm agent) holds
a long-lived bearer credential: `<prefix><32 url-safe random bytes>`, shown
once when issued and stored only as `hash_secret(...)`. `AgentCredentials`
owns the rules around that secret; the application keeps its rows, its SQL
and the join to whatever the credential belongs to.

```python
from datetime import timedelta

from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    AgentCredentialPolicy,
    AgentCredentials,
    pepper_from_env,
)

# The composition root: a weak or missing pepper refuses the boot.
policy = AgentCredentialPolicy(
    prefix="chagt_",
    hash_domain="agent-credential-v1",
    pepper=pepper_from_env("AGENT_CREDENTIAL_PEPPER"),
    pepper_name="AGENT_CREDENTIAL_PEPPER",
    default_lifetime=timedelta(days=365),
    max_lifetime=timedelta(days=3650),
)
credentials = AgentCredentials(policy)


# The application's repository: one lookup, no state predicates.
class SQLAlchemyAgentCredentialRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def by_hash(self, token_hash: str) -> tuple[AgentCredential, Agent] | None:
        # Keep the join and subject predicates the app has today (the
        # workspace pairing, the subject's liveness); drop only the
        # revoked_at / expires_at predicates, which the kit decides. No
        # workspace is known yet (the credential names it), so under the
        # kit's workspace statement scope this read says it is deliberate.
        return (
            await self._session.execute(
                select(AgentCredential, Agent)
                .join(
                    Agent,
                    (Agent.id == AgentCredential.agent_id)
                    & (Agent.workspace_id == AgentCredential.workspace_id),
                )
                .where(AgentCredential.token_hash == token_hash, Agent.deleted_at.is_(None))
                .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
            )
        ).one_or_none()


# Issuing, inside the command's unit of work.
issued = credentials.issue(now=clock(), lifetime=timedelta(days=payload.expires_in_days))
row = AgentCredential(prefix=issued.prefix, last4=issued.last4,
                      token_hash=issued.token_hash, expires_at=issued.expires_at, ...)
response = AgentCredentialIssued(..., token=issued.token)  # the plaintext, once

# Authenticating a request or a socket.
match = await credentials.authenticate(repository, bearer_value, now=clock())
if match is None:
    ...  # not this app's token, unknown, expired or revoked: one 401
credential, agent = match.credential, match.subject

# Rechecking a live connection after it claimed a lease.
still_valid = await credentials.recheck(repository, token, credential_id)

# Revoking, on the row the command loaded.
credentials.revoke(credential, now=clock(), reason="rotated")
```

- `AgentCredentialPolicy` is the per-app configuration: prefix, hash domain,
  pepper and its setting name, `max_token_length` (128), `default_lifetime`
  (`None` never expires), `max_lifetime` (`None` uncapped) and
  `touch_last_used_on_verify`. It validates the pepper with `require_pepper`
  and refuses settings that cannot work (an empty prefix, a NUL in the
  domain, a default lifetime beyond the cap, a "never" default under a cap).
- `AgentCredentials.issue(now=, lifetime=)` returns an `IssuedAgentCredential`
  (`token`, `token_hash`, `prefix`, `last4`, `issued_at`, `expires_at`).
  `lifetime` defaults to the policy's; a lifetime beyond `max_lifetime`, or
  `None` under a cap, raises `ValueError`. The plaintext and the hash are
  kept out of the dataclass `repr`.
- `authenticate(repository, token, now=)` answers `None` for every refusal
  alike: a value that fails `looks_like_token` (wrong prefix, longer than
  the cap, surrounding whitespace; the repository is not consulted), an
  unknown hash, an expired or a revoked credential. Otherwise it returns an
  `AuthenticatedAgentCredential` with the row, the subject the repository
  joined and `verified_at`. A credential is expired from the instant of
  `expires_at` on; a revocation wins over an expiry; naive stored datetimes
  (SQLite) are read as UTC.
- `touch_last_used_on_verify=True` (the default) stamps `last_used_at` on the
  returned row at authentication; the caller commits. Steaminator sets it to
  `False` and stamps from the agent's commands with `mark_used(credential)`.
- `recheck(repository, token, credential_id)` answers whether the token still
  authenticates as the credential a connection was admitted with: a
  revocation, an expiry or a rotation since then answers `False`.
- `revoke(credential, now=, reason=None)` stamps `revoked_at` once and answers
  `False` for a credential that was already revoked, leaving the first stamp.
  A `reason` goes to `revoked_reason`, which the row must then have.
- `credential_state(row, now=)` is the same judgement as a value:
  `AgentCredentialState.ACTIVE`, `EXPIRED` or `REVOKED`.

The repository's `by_hash` must not filter on `expires_at` or `revoked_at`;
the kit decides those. Everything else the app's lookup checks today stays
in it: the join on the subject's workspace as well as its id, and the
subject's own liveness (a deleted agent, an inactive server), so an
orphaned credential is refused. Membership checks on the issuing user and
the audit context stay where they are today, in the app's transport
dependency after `authenticate`.

## Invites

Any signed-in user may generate invites through `POST /invites` (or only
admins: `invite_creators`). An invite lasts `INVITE_TTL_DAYS` days, from the
server's environment: a whole number, at least 1 (no upper limit), 7 when
unset. It is read when the routers are built, so 0, a negative number or
anything that is not a whole number stops the application at startup
(`RuntimeError: INVITE_TTL_DAYS must be at least 1, got 0`,
`INVITE_TTL_DAYS must be an integer, got 'abc'`). Neither the application's code, an admin nor the request sets it:
`POST /invites` takes only `note`, and a body that names a lifetime
(`expiresIn`) gets 422 as an unknown field. The invite model needs an
`expires_at` column. The one exception is the deprecated bootstrap invite of
an application without `bootstrap=` (`ensure_first_invite(expires_in=)`,
`setup_inator_app(bootstrap_invite_expires_in=)`, 7 days by default, `"never"`
allowed): it keeps its own lifetime until that seed goes.

| Limit | Default | Effect |
|-------|---------|--------|
| lifetime | `INVITE_TTL_DAYS`, 7 days | every new invite |
| unused invites per creator | `5` | the next POST gets 409 `You already have 5 unused invites (limit 5). Revoke one or wait for one to expire.` |

`create_auth_bundle()` takes the cap as `invite_max_unused_per_user`,
`InvitesConfig` as `max_unused_per_user`; `None` removes it.

An invite counts toward its creator's cap while it could still be redeemed:
not redeemed, not revoked and not expired. Revoking one frees its place.
Codes created before 0.2.9 without an expiry keep working and count; nothing
migrates them, so an application that wants them gone revokes them. The
startup invite from `ensure_first_invite()` has no creator and counts for
nobody.

`create_invites_router()` refuses to build, with a `ValueError`, when:

- the invite model has no `expires_at` column;
- `max_unused_per_user` is not a positive integer, or the model has no
  `created_by_user_id` or `used_at`.

The cap is a count followed by an insert. On PostgreSQL the POST first takes
`SELECT … FOR NO KEY UPDATE` on the creator's user row, so a parallel POST by
the same user waits and then counts the new invite; the cap holds. SQLite has
no row locks: there the cap is checked per request, and parallel POSTs by one
user can pass it together.

## Requirements on your User / InviteCode models

`User` must expose:
- `id: int | UUID` (primary key)
- `username: str` (unique)
- `password_hash: str`
- optional: `email`, anything you list in `extra_register_fields`

New usernames are stripped, lowercased, and limited to 2–64 ASCII letters,
numbers, dots, underscores, and hyphens; they must start and end with a letter
or number so they remain safe URL path segments. Login keeps accepting legacy
stored usernames outside that registration pattern. Passwords must contain at
least 6 characters and at most 72 UTF-8 bytes, matching bcrypt without silent
truncation.

`create_auth_router()` runs registration hashes and login verification through
one `PasswordWorkLimiter` (four concurrent bcrypt calls by default). Login
copies the user ID and password hash, ends SQLAlchemy's read transaction, and
only then waits for bcrypt, so slow verification does not pin a DB connection.
Cancellation does not release limiter capacity until the underlying worker
has really stopped. Applications with a password-reset route must share the
same limiter instead of calling the synchronous wrappers on the event loop:

```python
password_work = PasswordWorkLimiter(max_concurrency=4)
auth = create_auth_bundle(
    # ...
    password_work_limiter=password_work,
)

# In an async reset mutation, before opening its write transaction:
new_hash = await password_work.hash_password(new_password)
```

The synchronous `hash_password()` / `verify_password()` functions remain for
scripts and already-offloaded code.

`POST /auth/register` is limited to 10 attempts per rolling minute for each
`Request.client` address by default. Configure
`AuthConfig.registration_rate_limit_per_minute`, or set it to `None`/`0` to
disable the in-process limiter. At most 4096 client buckets are retained;
`registration_rate_limit_max_clients` can tune that bound. A trusted proxy
middleware may replace `Request.client` with the validated originating client.
Multi-process or public deployments should keep an edge rate limit as the
shared first line of defense. `create_auth_bundle()` forwards both rate-limit
options to `AuthConfig`.

A client is its full address by default, and an IPv6 subscriber has at least
2^64 of them. `create_auth_bundle(rate_limit_client_key=ipv6_prefix_client_key())`
counts an IPv6 /64 as one client for the sign-in, registration and refresh
limits (another length: `ipv6_prefix_client_key(56)`); IPv4 clients stay
apart. Everyone in one /64, such as a household, then shares one budget. An
application's own `SlidingWindowRateLimiter` takes it as `key_resolver`.

### Invite codes and the failed-redemption budget

Generated invite codes look like `THING-7HX9-AS3K-M2QD`: the application's
`invite_code_prefix` (2–8 capitals, `WI` unless it names one) and twelve
characters of an alphabet without `0`/`O`/`1`/`I`, 60 bits. A typed code is
matched in any case, with or without its dashes, with spaces, and with or
without the prefix: `7hx9 as3k m2qd` is the same code. Codes from older kits
(`WI-7HX9-AS3K-M2QD`, and `WI-7HX9-AS`, 30 bits) still redeem until they
expire. The six-character body is read after `WI` or no prefix only, never
after the application's own: under the prefix `ABCDEF`, `ABCDEF234567` is
the prefixless twelve characters of `ABCDEF-ABCD-EF23-4567`. The bootstrap invite stays a `secrets.token_urlsafe(16)` string; any
code without the kit's shape (that one, codes an app inserts) only loses its
surrounding whitespace and must match its case exactly.

An invite model with `InviteCodeHintMixin` (a nullable `code_hint`
`String(8)` column) keeps no code: `code` holds the SHA-256 of the
normalised code (64 hex characters; the column is `String(64)` already) and
`code_hint` its last four characters. Plain SHA-256, as API tokens: the kit
has no application secret that survives a JWT-secret rotation, and a code is
short-lived and only admits a registration. Only the `POST /invites` answer
carries the code, so the UI shows it once; `GET /invites` answers
`HashedInviteOut` (`id`, `hint`, `code: null`), and `DELETE
/invites/by-id/{id}` revokes. Convert an existing table in the migration
that adds the column; every row (redeemed and revoked ones too) gets its
hash, and unused codes keep redeeming however they are typed:

```python
from inator_backend_kit import hash_plaintext_invite_codes

def upgrade() -> None:
    op.add_column("invite_codes", sa.Column("code_hint", sa.String(8), nullable=True))
    hash_plaintext_invite_codes(op.get_bind(), prefix="THING")
```

The per-client register limit cannot stop a guesser with many addresses (a
proxy pool, an IPv6 range). A second, global budget counts failed invite
redemptions from all clients together: by default 25 in a rolling 15 minutes
(100 an hour). Once it is spent, every `POST /auth/register` with an invite
answers 429 `Too many invalid invite codes. Try again later.` with
`Retry-After`, before the code is looked up, valid codes included: answering
a valid code while refusing wrong ones would let the guessing go on. At that
rate a 60-bit code is out of reach, and even 25 live 30-bit codes left from an
older kit have under a 0.2 % chance of being hit in 30 days.

The trade-off: whoever can send wrong codes can spend the budget on purpose
and hold real sign-ups off. Keep the window short so it clears within
minutes; a longer window at the same rate only makes that lockout longer.
Tune it with `invite_failure_limit` and `invite_failure_window_seconds` on
`create_auth_bundle()` or `AuthConfig`; `None` or `0` turns it off. Like the
other limits it is counted per process, so N workers allow N budgets.

## Secure browser sessions

The default auth contract remains the legacy stateless JSON token pair when
`browser_session` is omitted. **That mode is deprecated since 0.25.0 and goes
in 3.0**: its refresh tokens are neither rotated nor revocable, and every
application runs browser sessions; `create_auth_router` warns without one. Browser applications opt into the stateful
HttpOnly refresh-cookie contract by passing `BrowserSessionConfig`; the secure
mode is additive and does not require a compatibility flag in existing apps.

First add a concrete session model to the application's declarative registry:

```python
from inator_backend_kit import (
    BrowserSessionConfig,
    IntegerBrowserSessionMixin,
    create_auth_bundle,
    create_backend_dependencies,
)


class BrowserSession(IntegerBrowserSessionMixin, Base):
    __tablename__ = "browser_sessions"


deps = create_backend_dependencies(
    user_model=User,
    token_model=ApiToken,
    session_factory=async_session,
    # Access tokens are accepted only while their browser session is live.
    browser_session_model=BrowserSession,
)
auth = create_auth_bundle(
    # existing models/options...
    dependencies=deps,
    browser_session=BrowserSessionConfig(
        session_model=BrowserSession,
        # Explicit production origin remains correct behind TLS termination.
        public_origin="https://app.example",
        # Default matches an auth router mounted below /api.
        cookie_path="/api/auth",
    ),
)
```

Use `UUIDv7BrowserSessionMixin` when the application's users have UUIDv7 IDs.
Both variants use UUIDv7 session-family IDs and require an application-owned
Alembic migration for `browser_sessions` with these columns:

- `id UUID PRIMARY KEY`;
- `user_id` as the application's user-ID type, indexed, with
  `FOREIGN KEY ... REFERENCES users(id) ON DELETE CASCADE`;
- `current_jti_hash VARCHAR(64) NOT NULL UNIQUE`;
- timezone-aware `expires_at NOT NULL`, nullable `revoked_at`, and the standard
  timezone-aware `created_at`/`updated_at` columns;
- indexes on `user_id`, `current_jti_hash`, `expires_at`, and `revoked_at`.

For the device and address in the sessions list (2.10.0+) add
`BrowserSessionClientMixin` to the model (`class BrowserSession(
UUIDv7BrowserSessionMixin, BrowserSessionClientMixin, Base)`) and, in the same
release, a migration that adds two nullable columns: `user_agent VARCHAR(512)`
and `ip_address VARCHAR(64)`. Nothing else changes; leaving it out keeps the
list without them.

For how each session signed in (2.11.0+: a "Password" or "SSO"/provider chip
in ui-kit's Sessions page) add `BrowserSessionSignInMixin` the same way
(`class BrowserSession(UUIDv7BrowserSessionMixin, BrowserSessionClientMixin,
BrowserSessionSignInMixin, Base)`) with a migration that adds two nullable
columns, `auth_method VARCHAR(16)` and `auth_provider VARCHAR(64)`:

```python
def upgrade() -> None:
    with op.batch_alter_table("browser_sessions") as batch:
        batch.add_column(sa.Column("auth_method", sa.String(length=16), nullable=True))
        batch.add_column(sa.Column("auth_provider", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("browser_sessions") as batch:
        batch.drop_column("auth_provider")
        batch.drop_column("auth_method")
```

With exactly those types `alembic revision --autogenerate` finds nothing more
to do. The kit records `password` for a password login or registration and
`sso` plus the provider's name (`OIDC_BUTTON_LABEL`) for single sign-on;
refresh rotation keeps both. Sessions that started before the migration list
`null` for both until they end (a refresh does not fill them in: the kit
cannot know how they signed in).

Deploy that migration before enabling `BrowserSessionConfig`; the router fails
fast when `session_model` is missing or does not expose the required fields.
`create_auth_router()` refuses to start when `AuthConfig.get_current_user`, and
`create_auth_bundle()` when the `get_jwt_user` or `get_current_user` of the
dependencies it is given, was built by the kit against a different session
model than `BrowserSessionConfig.session_model`, or none. Only those
dependencies are checked: any other JWT dependency an application builds with
`make_get_current_user(...)` or `make_jwt_or_token_auth(...)` must pass the
same `browser_session_model` itself, or it keeps accepting the access tokens of
revoked sessions. A dependency the application wrote itself is not inspected.
The database stores only the SHA-256 digest of the current JWT ID. Refresh uses
one atomic compare-and-swap `UPDATE`, so a refresh generation can be consumed
only once. A validly signed replay of an already consumed generation revokes
the complete family, so a stolen stale token cannot race forward indefinitely.
`BrowserSessionConfig(refresh_reuse_grace=timedelta(seconds=10))` (off by
default, a minute at most) makes one exception: for that long after a refresh,
the token it replaced gets the same successor again. A page that reloads before
the new cookie arrives, or two tabs refreshing at once, then stays signed in.
Whoever holds the replaced token has the same few seconds; a later replay, or
one of any older token, still ends the family. It needs no migration.
The family has one absolute, non-sliding expiry: rotation never extends the
database row, JWT, or cookie beyond the expiry chosen at login/registration.
The auth-router lifespan also removes one bounded batch of old expired or
revoked families every 15 minutes. Rows are retained for seven days by default
and each pass is capped at 500 deletes. Configure `cleanup_interval`,
`cleanup_retention`, and `cleanup_batch_size` on `BrowserSessionConfig`;
`cleanup_interval=None` disables the background job. Cleanup uses the required
`expires_at` and `revoked_at` indexes independently, retries after transient DB
errors, and is cancelled before application database resources shut down.

In this mode:

- `POST /auth/register` and `POST /auth/login` return only
  `{"access_token": "..."}` and set the refresh JWT as a
  `Secure; HttpOnly; SameSite=Strict` cookie;
- `POST /auth/refresh` reads and atomically rotates that cookie and returns
  only a new access token. OpenAPI documents it as an `APIKeyCookie`. It takes
  no request body: without the cookie it answers 401 `Missing refresh token`,
  even when the body carries a validly signed refresh token, so no token
  issued before a logout, revoke-all or password change can start a session.
  A `Cookie` header that carries the refresh cookie's name more than once
  (another host of the parent domain set one: cookie tossing) gets 401
  `refresh_cookie_ambiguous` (`REFRESH_COOKIE_AMBIGUOUS`) and clears nothing:
  clearing could delete only this host's own cookie and leave the tossed one
  for the next refresh, so every refresh is refused until the user clears the
  site's cookies, and no session is swapped. This holds only while the
  browser has its own refresh cookie: a signed-out browser that carries just
  a tossed one is still refreshed into that session. The `__Host-` rename
  planned for 3.0 closes that; until then, no untrusted host may share the
  parent domain;
- the server also sets a signed, credential-free HttpOnly family-hint cookie.
  Its default name is `<cookie_name>_family`; it outlives the refresh cookie by
  `family_cookie_grace` (five minutes by default) so logout can still identify
  and revoke a family if the browser omits an expired refresh cookie or a
  delayed rotation response has not landed yet. Override
  `family_cookie_name` only when namespacing requires it;
- `POST /auth/logout` revokes the presented refresh family (falling back to
  the family hint) and expires both cookies with matching path attributes.
  With more than one refresh cookie or hint in the `Cookie` header it revokes
  the family of each, so a tossed cookie the host-only clear cannot reach is
  dead too;
- authenticated `POST /auth/revoke-all` revokes every browser-session family
  for the bearer user, and the family of every refresh cookie and hint the
  request carries (as logout does), and expires both cookies on the current
  browser (and, opt-in, deletes the user's API tokens: see below);
- the account's own sessions (ui-kit `SettingsSessionsPage`, Settings →
  Security → Sessions): `GET /auth/sessions` lists the bearer user's live
  sessions (`BrowserSessionOut`: `current` for the calling one, first, then
  by last activity; `created_at`, `last_active_at` = its last sign-in or
  refresh, `expires_at`, and `ip_address`, `user_agent` with the
  `browser` / `os` / `device` read from it by `parse_user_agent`).
  `DELETE /auth/sessions/{id}` signs one out, at once: its access tokens
  fail on their next request and its refresh cookie is dead; the calling
  session's own id signs this browser out (both cookies expired). `POST
  /auth/sessions/revoke-others` signs out every other session of the user
  (`{ok, revoked}`). Only the user's own sessions match: another account's
  id is 404 `session_not_found`, as an unknown or ended one. All three need
  a browser session's access token (an API token is 403
  `sessions_require_browser_session`); the two that end sessions need the
  trusted `Origin`, as logout does. The device and address come from
  `BrowserSessionClientMixin` (two nullable columns, `user_agent` and
  `ip_address`), which an application adds to its session model with a
  migration that only adds them. The kit records both at sign-in and at
  every refresh (`request.client`: behind a proxy, configure the ASGI
  server's trusted proxies, uvicorn's `FORWARDED_ALLOW_IPS`), a single
  sign-on session included (2.11.0+; before, at its first refresh). How the
  session signed in (`auth_method`: `password` or `sso`, and `auth_provider`,
  the single sign-on provider's name) comes from `BrowserSessionSignInMixin`,
  two more nullable columns added the same way. Without the mixins the list
  has the times and `null` for the rest; a session from before a migration
  gets its device and address at its next refresh and keeps `null` for how
  it signed in;
- every access token names the browser session it was issued for (`sid`).
  Dependencies built with `browser_session_model` (`create_backend_dependencies`,
  `make_get_current_user`, `make_jwt_or_token_auth`) accept it only while that
  session exists, belongs to the token's user, is not revoked and has not
  expired. Logout, revoke-all, refresh-reuse detection and session expiry
  therefore end the session's access tokens on their next request instead of
  at their own expiry. The user and the session are read together in one
  statement by primary key. Refresh rotation keeps the session, so an access
  token issued before a rotation stays valid until it expires;
- those dependencies refuse an access token without `sid` with 401: one issued
  before 0.2.8, or one minted by `make_access_token()` without `session_id`.
  The `@inator/ui-kit`
  client answers a 401 with one cookie refresh and a retry, so a browser that
  still holds such a token receives a bound one without signing in again.
  Tests mint a bound token with `make_access_token(security, user.id,
  session_id=session.id)` for a live `BrowserSession` row, or sign in through
  `/auth/login`. API tokens (`X-API-Token`) are opaque, carry no session and
  are unaffected, and the legacy stateless token pair (no `browser_session`)
  keeps accepting tokens without `sid`;
- every cookie-session auth POST requires an exact trusted `Origin`. The
  explicit `public_origin` is preferred in production so an internal HTTP ASGI
  scheme cannot weaken or break the check behind TLS termination. Additional
  exact origins may be listed in `allowed_origins` (or, through the
  environment loader, `BROWSER_SESSION_ALLOWED_ORIGINS`); when `public_origin`
  is omitted, the request's own origin is accepted for same-origin
  deployments. Every trusted origin must use HTTPS with secure cookies; an
  HTTP origin requires the explicit two-flag insecure development
  configuration below. A missing `Origin` gets `403 {"detail": "Origin header
  required"}`; any other origin gets a coded 403 (`origin_not_allowed`, params
  `origin`, `expected_origin`, `source`: `configured` or `request`) that
  `@inator3000/ui-kit`'s sign-in page turns into "This page is open at …, but
  the app's address is …" with a button to that address, and one server log
  warning per refused origin names both addresses;
- the cookie never uses `SameSite=None`; only `strict` and `lax` are accepted.

Production cookies are secure by default. Applications can use the shared
environment loader so local and self-hosted deployments do not need custom
cookie wiring:

```python
from inator_backend_kit import browser_session_config_from_env

browser_session_config_from_env(
    session_model=BrowserSession,
    cookie_path="/api/auth",
)
```

The public origin belongs to the deployment. Leave `default_public_origin`
out and set `BROWSER_SESSION_PUBLIC_ORIGIN` in the environment; the loader then
refuses to start without it. The argument remains only for callers that have
not moved their origin into the environment yet.

HTTPS remains the fail-closed default. Plain HTTP requires both an exact
local/LAN origin and an explicit acknowledgement; neither value is inferred
from an insecure application default:

```dotenv
BROWSER_SESSION_PUBLIC_ORIGIN=http://192.168.1.20:8000
BROWSER_SESSION_ALLOW_INSECURE=1
```

An install reached at more than one address lists the others, comma-separated,
in `BROWSER_SESSION_ALLOWED_ORIGINS` (each checked like the public origin; they
join `allowed_origins` passed in code). The public origin stays the address
for links, invites and single sign-on; see
[deployment configuration](docs/deployment-configuration.md).

Accepted insecure hosts are loopback/private/link-local IP addresses,
single-label local hostnames, and `.localhost`, `.local`, `.lan`, or
`.home.arpa` names. Public HTTP origins, ambiguous boolean values, and HTTP without the
opt-in stop application startup. `HttpOnly`, `SameSite`, rotation, reuse
detection, and revocation remain enabled; only the cookie's `Secure` attribute
is relaxed. Applications that construct `BrowserSessionConfig` directly can
still use the lower-level `secure=False, allow_insecure_dev=True` pair.

When an application changes `api_prefix`, it must set `cookie_path` to the
matching auth prefix.

`InviteCode` must expose:
- `code: str`
- `used_at: datetime | None`
- `used_by_user_id: int | UUID | None`
- `created_by_user_id: int | UUID | None`
- `expires_at: datetime | None` (timezone-aware) unless invite expiry is
  switched off; see [Invites](#invites)
- optional: `note`, `revoked_at` (without it, revoking deletes the row)

`InviteCodeMixin` and `UUIDv7InviteCodeMixin` provide all of them.

### Password change

In browser-session mode the auth router also serves `POST /auth/password`.
An application on `create_auth_bundle(..., browser_session=...)` mounts
nothing extra; the route comes with `auth_router`. The legacy stateless token
pair has no sessions to sign out, so it gets no such route.

```http
POST /api/auth/password
Authorization: Bearer <access token>
Origin: https://app.example
Content-Type: application/json

{"current_password": "...", "new_password": "...", "revoke_api_tokens": false}
```

`revoke_api_tokens` is optional and defaults to `false`; see the next section.

On success it answers `204 No Content`, stores the new hash, and in the same
transaction revokes every other browser session of the user: their access
tokens and refresh cookies stop working on their next request. The session
that made the request stays signed in and keeps refreshing. A sign-in with the
old password that was still checking it when the change committed gets 401:
login locks the user row while the verified hash is still current before it
creates a session, so it either finishes before the change, whose revocation
then ends it, or sees the new hash. By default API tokens are not
touched: they are separate credentials the user creates and revokes on the
tokens page. Someone who held a stolen session could have created one, and it
survives the change, so the application points the user to the tokens page
after a change to revoke any they do not recognise, lets the user end them
with the change, or ends them on every change (next section).

### Revoking API tokens with the sessions (opt-in)

The user can ask for it on one password change: `"revoke_api_tokens": true`
in the `POST /auth/password` body deletes every API token of the user in the
transaction that stores the new hash, exactly as the application-wide option
below does. Without the field, or with `false`, the tokens stay (unless the
application option is on). Only a JSON boolean is accepted; anything else is
FastAPI's 422 validation list, and nothing changes. The router needs
`token_model` for it, which `create_auth_bundle()` always passes; an
`AuthConfig` without one refuses the request with 422
`api_token_revocation_unavailable` before it changes the password, so the
user is never told their tokens ended when they did not. The UI kit's
`PasswordChangeButton` offers it as an unchecked "Also revoke all API tokens"
checkbox with `offer-token-revocation`. An older backend kit ignores the
field and keeps the tokens, so turn that UI option on only together with a
backend kit that has it (0.16.0 or newer).

The rule for every way to set a new password is the same: the API tokens end
when whoever sets it asks for that, or always with the option below, and
otherwise keep working. The user asks in `POST /auth/password`, an admin with
`revoke_api_tokens` when issuing a reset code, the operator with
`set-password --revoke-api-tokens`.

Two independent options of `create_auth_bundle()` (and `AuthConfig`, which
also needs `token_model`) make a session-ending action always end the
account's API tokens, whatever the request says (a checkbox beside
`token_revoked_on_password_change=True` would offer a choice there is not):

| Option | Effect |
| --- | --- |
| `token_revoked_on_password_change=True` | a successful `POST /auth/password` or `POST /auth/password-reset` (an admin's reset code) deletes every API token of the user, in the transaction that stores the new hash |
| `token_revoked_on_revoke_all=True` | `POST /auth/revoke-all` ("sign out everywhere") deletes every API token of the user, in the transaction that revokes the sessions |

Both default to `False`, so an application that upgrades without setting them
keeps its tokens across both actions, as before. Either needs
`browser_session`: the legacy token contract has neither route, and the
bundle refuses the option without it. The deletion covers the user's tokens
in every workspace, also when the request session is bound to one or the
workspace statement scope fails closed. A refused password change deletes
nothing. A script holding a deleted token gets 401 on its next request.

Turning one on changes what the user should be told: the UI kit's password
dialog says by default that API tokens keep working, so set the UI kit's
matching copy option together with the backend one.

Refusals carry the kit's error shape, `{"detail": {"code", "message"}}`, with
these codes, exported from `inator_backend_kit.auth`:

| Status | `detail.code` | When |
| --- | --- | --- |
| 400 | `current_password_invalid` (`CURRENT_PASSWORD_INVALID`) | the current password is wrong, or it was changed by another request meanwhile |
| 403 | `password_change_requires_browser_session` (`PASSWORD_CHANGE_REQUIRES_BROWSER_SESSION`) | the request did not authenticate with a browser session's access token, e.g. an `X-API-Token`, when the router's user dependency admits one |
| 422 | `password_policy_violation` (`PASSWORD_POLICY_VIOLATION`) | registration would refuse the new password; `params` carries `min_length` and `max_bytes` |
| 422 | `api_token_revocation_unavailable` (`API_TOKEN_REVOCATION_UNAVAILABLE`) | `revoke_api_tokens` is `true`, but the router was built without `token_model`; nothing changed |
| 429 | `password_change_rate_limited` (`PASSWORD_CHANGE_RATE_LIMITED`) | the client is over its login limit; `Retry-After` says for how long |

A wrong current password is a 400, not a 401, so the UI kit's client does not
mistake it for an expired session. A request without a valid access token
still gets the plain 401 of every protected route, an untrusted `Origin` the
403 of every cookie-session POST, and a malformed body FastAPI's 422
validation list. The session revoked while the new hash is computed, for
instance by revoke-all on another device, also answers 401 and changes
nothing.

Every attempt spends one request of the client's login budget
(`login_rate_limit_per_minute`, 30 per rolling minute by default), the same
bucket `/auth/login` draws on, so a stolen session cannot guess the current
password faster than the sign-in form allows. With the login limit disabled
the route is not limited either. bcrypt runs through the bundle's
`PasswordWorkLimiter`, after the request's read transaction is released, as
login does.

To adopt it, an application:

- adds `PasswordSettingsPanel` with `usePasswordChange({ api })` to its
  settings page. They are in `@inator/ui-kit` from 0.3.0 (ui-kit#27);
- when its `.ci/smoke.json` declares `api.tagged_operations`, adds
  `"POST /api/auth/password"` to the `auth` list there; smoke then fails on
  the unlisted operation until it does. It is a bearer-protected POST like
  `/auth/revoke-all`: not public, no `operation_security_schemes` override,
  and not a required operation, since smoke only calls GET routes.

## Licence

MIT, see [LICENSE](LICENSE).

## Source

[github.com/inator3000/backend-kit](https://github.com/inator3000/backend-kit).
Releases and their notes: [CHANGELOG.md](CHANGELOG.md).
