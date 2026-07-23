# inator-backend-kit

Shared FastAPI building blocks for the Inator3000 family.

Requires Python 3.14 or newer.

## Install

```toml
# pyproject.toml of a sister project
[project]
dependencies = [
  "inator-backend-kit",
]

[tool.uv.sources]
inator-backend-kit = { index = "inator" }

[[tool.uv.index]]
name = "inator"
url = "https://gitea.misaka.ai/api/packages/inator3000/pypi/simple/"
explicit = true
```

Use the deploy environment's read-only registry credentials and commit
`uv.lock`; the lockfile pins the exact immutable dev or release artifact.

## Quick wiring

```python
# backend/app.py
from fastapi import FastAPI
from inator_backend_kit import (
    security_config_from_env, create_auth_router, make_get_current_user,
    make_version_router, ensure_first_invite,
)
from pydantic import BaseModel
from db.models import User, InviteCode
from db.session import async_session  # your project's sessionmaker

SEC = security_config_from_env()

async def get_db():
    async with async_session() as s:
        yield s

get_current_user = make_get_current_user(User, get_db, SEC)


class UpdateMeIn(BaseModel):
    avatar_url: str | None = None
    locale: str | None = None
    email: str | None = None


def user_out(u: User) -> dict:
    return {
        "id": u.id, "username": u.username, "email": u.email,
        "avatar_url": u.avatar_url, "locale": u.locale, "is_admin": u.is_admin,
    }


def apply_update(u: User, payload: UpdateMeIn) -> None:
    if payload.avatar_url is not None: u.avatar_url = payload.avatar_url
    if payload.locale     is not None: u.locale = payload.locale
    if payload.email      is not None: u.email = payload.email


app = FastAPI()
app.include_router(make_version_router(app_version="0.1.0"))
app.include_router(create_auth_router(AuthConfig(
    user_model=User, get_db=get_db, get_current_user=get_current_user,
    security=SEC, user_out_fn=user_out,
    update_me_schema=UpdateMeIn, apply_update_fn=apply_update,
    invite_model=InviteCode,
)))


@app.on_event("startup")
async def _seed_invite():
    async with async_session() as s:
        await ensure_first_invite(s, InviteCode)
```

That's the whole auth surface. Project code only declares its
`User`/`InviteCode` SQLAlchemy classes and the small `UpdateMeIn`
schema; everything else lives here.

## What's in the kit

| Symbol                  | Purpose                                                      |
|-------------------------|--------------------------------------------------------------|
| `SecurityConfig`        | dataclass for JWT secret + TTLs                              |
| `hash_password` / `verify_password` | bcrypt wrappers                                    |
| `make_access_token` / `make_refresh_token` / `decode_token` | JWT helpers     |
| `make_get_current_user` | builds the standard Bearer auth dependency for your project  |
| `create_auth_router`    | factory for /register, /login, /refresh, /me, PATCH /me     |
| `make_version_router`   | `/version` endpoint                                          |
| `get_git_info`          | low-level VersionInfo dataclass                              |
| `ensure_first_invite`   | bootstrap helper — random invite printed to stdout on startup |
| `create_tokens_router`  | `/tokens` GET/POST/DELETE for long-lived API tokens          |
| `make_api_token_auth`   | dep that resolves `X-API-Token` header → User                |
| `make_jwt_or_token_auth`| dep accepting EITHER Bearer JWT OR `X-API-Token`             |
| `setup_inator_app`      | shared middleware, auth/system routes, DB readiness and SPA   |
| `hash_token` / `generate_token` / `parse_expires_in` | token helpers                  |
| `parse_entity_id` / `entity_id_parser_for_model` | integer-or-UUID boundary parsing |
| `uuid7` / `UUIDv7PrimaryKeyMixin` | RFC 9562 UUIDv7 IDs without a DB extension |
| `CreatedAtMixin` / `UpdatedAtMixin` / `SoftDeleteMixin` | shared lifecycle columns |
| `WorkspaceMixin` / membership mixins | UUIDv7 workspaces with integer or UUID users |
| `WorkspaceOwnedMixin` | UUIDv7 workspace ownership for domain records |
| actor audit / deleted-by mixins | integer- or UUID-user audit FKs |
| `make_get_current_workspace` | header/token/fallback workspace resolver |
| `make_personal_workspace_provisioner` | atomic one-personal-workspace registration hook |
| `CursorCodec` / `CursorPage` | versioned, resource-bound keyset cursors |
| `apply_keyset` / `build_cursor_page` | safe SQL ordering/filtering and page projection |
| `workspace_owned_row_or_404` | one-query workspace lookup without ID disclosure |
| `flush_or_409` / `commit_or_409` | duplicate-only IntegrityError translation |
| `archive_row` / `restore_row` / guards | small lifecycle helpers without generic CRUD |

`setup_inator_app()` installs a liveness endpoint at `/api/health` and a
database-aware readiness endpoint at `/api/ready`. Readiness executes
`SELECT 1` through the supplied `get_db` dependency and returns HTTP 503 with
`{"ok": false}` while SQLAlchemy reports the database unavailable. Both paths
follow a custom `api_prefix`.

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
    WorkspaceConfig,
    WorkspaceRole,
    create_auth_bundle,
    create_workspaces_router,
    make_get_current_workspace,
    make_personal_workspace_provisioner,
    make_require_workspace_roles,
    make_workspace_me_extra,
)

jwt_workspace_config = WorkspaceConfig(
    workspace_model=Workspace,
    membership_model=WorkspaceMembership,
    get_db=deps.get_db,
    get_current_user=deps.get_jwt_user,
)
domain_workspace_config = WorkspaceConfig(
    workspace_model=Workspace,
    membership_model=WorkspaceMembership,
    get_db=deps.get_db,
    get_current_user=deps.get_current_user,  # JWT or API token
)
get_jwt_workspace = make_get_current_workspace(jwt_workspace_config)
get_current_workspace = make_get_current_workspace(domain_workspace_config)
get_writable_workspace = make_require_workspace_roles(
    get_current_workspace,
    WorkspaceRole.OWNER,
    WorkspaceRole.EDITOR,
)

auth = create_auth_bundle(
    user_model=User,
    invite_model=InviteCode,
    token_model=ApiToken,
    dependencies=deps,
    token_prefix="health_",
    after_register_fn=make_personal_workspace_provisioner(
        Workspace, WorkspaceMembership
    ),
    me_extra_fn=make_workspace_me_extra(Workspace, WorkspaceMembership),
    get_current_workspace=get_jwt_workspace,  # token CRUD stays JWT-only
)
app.include_router(
    create_workspaces_router(jwt_workspace_config), prefix="/api"
)
```

Profile PATCH fields are optional. By default only `avatar_url` and `email`
accept an explicit `null`; pass `nullable_profile_fields=` to customize that
set. Omitted fields are never overwritten.

`GET /auth/me` now includes `workspaces` and `default_workspace_id`. Domain
requests select their workspace with `X-Workspace-ID`. The resolver verifies
membership on every request. With exactly one membership the header may be
omitted; with several it returns `workspace_required`. API tokens carry one
immutable workspace scope: they may omit the header, while a supplied header
must match. Workspace state is intentionally not stored in a JWT.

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
    build_cursor_page,
    make_page_size_dependency,
)

panel_cursor = CursorCodec(
    namespace="labs.panels",
    sort="panel_date_desc",
    key_types=(date, int),  # switch int to UUID with the table migration
    version=1,
)
get_page_size = make_page_size_dependency(default=50, maximum=100)


@router.get("/panels")
async def list_panels(
    cursor: str | None = None,
    limit: int = Depends(get_page_size),
    db: AsyncSession = Depends(get_db),
):
    values = panel_cursor.decode_or_422(cursor) if cursor else None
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
`CursorCodec` when cursors must also be tamper-evident. Namespace, sort and
version mismatches have distinct error codes through `decode_or_422()`.

`keyset_predicate` uses SQLAlchemy bound expressions, not raw SQL. Null sort
keys are deliberately rejected; use an endpoint-specific non-null `coalesce`
expression so its ordering policy is explicit.

## Ownership, duplicate and lifecycle helpers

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
    TokensConfig, create_tokens_router, make_jwt_or_token_auth,
)
from db.models import ApiToken, User

# /tokens management — JWT-protected (only logged-in users manage their tokens)
app.include_router(create_tokens_router(TokensConfig(
    token_model=ApiToken,
    get_db=get_db,
    get_current_user=get_jwt_user,
    get_current_workspace=get_jwt_workspace,
    prefix="mn_",
), prefix="/api/tokens"))

# Use this dep on data routes to accept either a JWT or X-API-Token header.
get_user_or_token = make_jwt_or_token_auth(
    user_model=User, token_model=ApiToken, get_db=get_db, security=SEC,
)
app.include_router(
    items.router, prefix="/api/items",
    dependencies=[Depends(get_user_or_token)],
)
```

`last_used_at` is updated at most once per 60s (configurable via
`touch_threshold_seconds`) to keep the hot path cheap.

Token create payloads never contain a workspace ID. The tokens router takes it
from the verified JWT workspace context, and list/revoke queries filter both
`user_id` and `workspace_id`. Domain API-token authentication stores the token
row on request-local state so `make_get_current_workspace` can enforce its
scope without changing the route's current-user type.

## Requirements on your User / InviteCode models

`User` must expose:
- `id: int | UUID` (primary key)
- `username: str` (unique)
- `password_hash: str`
- optional: `email`, anything you list in `extra_register_fields`

`InviteCode` must expose:
- `code: str`
- `used_at: datetime | None`
- `used_by_user_id: int | UUID | None`
