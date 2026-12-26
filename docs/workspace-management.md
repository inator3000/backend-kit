# Workspace management

`inator_backend_kit.workspace_management` gives the routes Settings → Workspace
runs (ui-kit `SettingsGeneralPage`, `SettingsMembersPage`, `JoinWorkspaceDialog`):
make a workspace, rename and delete it, change members' roles, remove a member or
leave, and invite links that bring an existing account in. The module docstring
lists every route and refusal.

**Provisional.** It is thinginator3000's own workspace routes
(`application/workspaces/commands.py`) moved here; cookinator3000 is the first
application on it (the workspaces round, 2026-11-28), with its own route tests
and isolation probe. It stays provisional until cookinator3000 runs on it in
production and thinginator3000 has replaced its copy with it; until then a
breaking change is a minor release with a migration note.

## 1. The invite table (only for invite links)

```python
# workspace_management exports the same name; this module loads no FastAPI,
# for an application layer that imports its ORM models and stays transport-free.
from inator_backend_kit.workspace_management_models import UUIDv7UserWorkspaceInviteMixin

class WorkspaceInvite(UUIDv7UserWorkspaceInviteMixin, Base):  # IntegerUserWorkspaceInviteMixin for integer users
    __tablename__ = "workspace_invites"
    __table_args__ = (
        CheckConstraint("role IN ('editor', 'viewer')", name="ck_workspace_invites_role"),
    )
```

Its migration (UUID users):

```python
op.create_table(
    "workspace_invites",
    sa.Column("id", sa.Uuid(), nullable=False),
    sa.Column("workspace_id", sa.Uuid(), nullable=False),
    sa.Column("code_hash", sa.String(64), nullable=False),
    sa.Column("role", sa.String(16), nullable=False),
    sa.Column("note", sa.String(128), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
    sa.Column("used_by_user_id", sa.Uuid(), nullable=True),
    sa.CheckConstraint("role IN ('editor', 'viewer')", name="ck_workspace_invites_role"),
    sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
    sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
    sa.ForeignKeyConstraint(["used_by_user_id"], ["users.id"], ondelete="SET NULL"),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("code_hash"),
)
op.create_index("ix_workspace_invites_workspace_id", "workspace_invites", ["workspace_id"])
```

(Generate it with `alembic revision --autogenerate` against your own naming
convention; the columns above are what the mixin maps.) The table is looked up
by its code from outside any workspace: list it among the isolation probe's
unscoped tables.

## 2. The router

Mount it with the browser-session `WorkspaceConfig` (the bundle's `jwt_config`),
beside `create_workspaces_router`:

```python
app.include_router(
    create_workspace_management_router(WorkspaceManagementConfig(
        workspaces=jwt_workspace_config,
        user_model=User,
        invite_model=WorkspaceInvite,          # None: no invite routes
        user_avatar_model=UserAvatar,          # members' pictures (photos extra)
        browser_session_model=BrowserSession,  # members' last activity
        api_token_model=ApiToken,
    )),
    prefix="/api",
)
```

Hooks for what the application keeps beside the kit's tables:

| hook | when | for |
|---|---|---|
| `on_create(db, workspace, membership)` | after a new workspace and its owner are flushed | starter data |
| `before_delete(db, workspace)` | in the delete's transaction | refuse (raise an `HTTPException`); return an async callable that runs after the commit (files on disk) |
| `before_member_removed(db, workspace_id, user_id, actor_id)` | in the removal's transaction, after the kit's checks, before the membership row goes, under the workspace's lock: database work only | hand on rows that reference the membership (a `RESTRICT` foreign key would refuse the delete: a 500), or refuse (raise a semantic error, e.g. `ConflictError`, registered in the app's catalog); `actor_id` is the owner removing them or the member leaving |
| `on_member_removed(db, workspace_id, user_id)` | in the removal's transaction | forget what a former member should not keep (notifications about it); return an async callable that runs after the commit (close their live connections, which must not reopen before the removal is committed) |
| `detail_extra(db, workspace, membership)` | `GET /workspaces/{id}` | more fields; give a `detail_response_model` subclassing `WorkspaceDetailOut` |

Every workspace-owned row must cascade from `workspaces` (`WorkspaceOwnedMixin`
does): a delete removes the workspace row and lets the database take the rest.
An account's `default_workspace_id` (when the user model has one) goes back to
`NULL` when it leaves or is removed; give its foreign key `ondelete="SET NULL"`
for a delete.

## 3. The rules

- Only an owner renames, deletes, changes roles, removes others and makes or
  revokes invites (`403 workspace_owner_required`); any member leaves.
- A workspace keeps an owner: the only owner is not demoted or removed and
  cannot leave (`409 workspace_last_owner`).
- A personal workspace stays its owner's: not deleted, not left, its owner not
  demoted or removed (`409 workspace_personal`).
- A delete needs the name typed exactly (`400 workspace_confirm_mismatch`).
- An invite makes an editor or a viewer, lasts 1–30 days (default 7) and is good
  once; a used, revoked, expired or unknown code is the same `404
  workspace_invite_not_found`; a member accepting is `409
  workspace_already_member` and leaves it unused.
- A link is as good as its maker: removing a member, a member leaving and a
  change of role revoke the unused links that person made in the workspace, and
  a link whose maker is not an enabled owner there now (`users.disabled_at`,
  or the account is gone) is the same `404` and not listed.
- To a non-member the workspace does not exist (`404 workspace_not_found`).
- An API token manages no workspace (`403 workspace_management_browser_only`).
- Every change locks the workspace row first (PostgreSQL), so two owners
  demoting each other at once cannot leave it without an owner, and an invite
  accepted while its workspace is deleted is refused (`404`), not deadlocked:
  accepting reads the invite, locks its workspace row, then the invite again.
