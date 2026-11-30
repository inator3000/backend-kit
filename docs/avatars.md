# Account avatars

`inator_backend_kit.avatars` (the `photos` extra) gives every account one square picture.
The browser half is the UI kit's `src/v2/avatars` (`AvatarField` in Settings → Account,
`AccountAvatar` wherever a person is shown).

**Provisional.** Thinginator3000 is the first application (thinginator3000#337), paired with
`@inator/ui-kit` 2.1.0, the release that carries `src/v2/avatars` (ui-kit #310; ui-kit 2.0.0 is
out, so #310 ships in its next minor, cut after this module is merged). The API may still
change until Thinginator runs it in production.

The routes make one call each to `AvatarService` (set, remove, the served picture), whose commands
own their transaction through a unit of work over `SQLAvatars` (which never commits). The picture is
made before the command starts, so no transaction waits on Pillow. A new picture is one
`INSERT … ON CONFLICT (user_id) DO UPDATE`, so two first uploads at once (a double submit, two tabs)
leave one row and both answer 200.

## Adopting it

1. The table, and its migration:

   ```python
   from inator_backend_kit.avatar_models import UUIDv7UserAvatarMixin  # IntegerUserAvatarMixin for int ids

   class UserAvatar(UUIDv7UserAvatarMixin, Base):
       __tablename__ = "user_avatars"
   ```

   `inator_backend_kit.avatar_models` loads no FastAPI, so an application layer that imports
   its ORM models stays transport-free; `inator_backend_kit.avatars` exports the same mixins.

   ```python
   op.create_table(
       "user_avatars",
       sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
       sa.Column("image", sa.LargeBinary(), nullable=False),
       sa.Column("sha256", sa.String(64), nullable=False),
       sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
       sa.CheckConstraint("length(image) BETWEEN 1 AND 262144", name="ck_user_avatars_image_size"),
   )
   ```

2. The routes, under the API prefix:

   ```python
   app.include_router(create_avatar_router(AvatarRouterConfig(
       model=UserAvatar, get_db=get_db, get_current_user=get_current_user,
       can_view=shares_a_workspace,  # default: any signed-in account
   )), prefix="/api")
   ```

3. `/auth/me`: `create_auth_bundle(..., me_extra_fn=avatar_me_extra(UserAvatar, workspace_me_extra))`.
   With single sign-on, `avatar_me_extra(UserAvatar, workspace_me_extra, oidc=sso)` also says whether the
   picture is the provider's (`avatar_source`, `avatar_sso_label`; docs/oidc.md "The provider's picture").
4. Lists of people: `await avatar_urls(db, UserAvatar, user_ids)` → `{user_id: url}`; put it in each row as `avatar`.
5. The admin's Users page: `create_auth_bundle(..., setting_model=KitSetting, avatar_model=UserAvatar)`; each
   `/admin/users` row (and the row a change answers) has `avatar`, null without a picture. `avatar_prefix` is the
   prefix the avatar routes are mounted under (`/api` by default, as in step 2). The admin fetches every row's
   picture, so `can_view` must admit an admin, or the rows of accounts the admin shares no workspace with answer
   404 (the page then shows their initials):

   ```python
   async def can_view(db, viewer, owner_id):
       return viewer.is_admin or await shares_a_workspace(db, viewer, owner_id)
   ```

## Routes

- `PUT /auth/avatar` — `multipart/form-data`: `file`, `crop_x`, `crop_y`, `crop_w`, `crop_h` (fractions of the
  upright picture). → `{"avatar": "/api/avatars/<user id>/<version>"}`. The crop is made square around its centre
  (its shorter side). 413 over 10 MiB; 422 `avatar.unsupported_type`, `avatar.invalid_crop`, `avatar.malformed`;
  429 over 20 a minute.
- `DELETE /auth/avatar` — 204, also without a picture.
- `GET /avatars/{user_id}/{version}` — `image/webp`, `immutable`; 404 `avatar.not_found` for an old version, no
  picture, or a viewer `can_view` refuses (the owner always sees their own).

## What is stored

Only the re-encoded 256 × 256 WebP (8-30 KB), never the upload: EXIF, GPS, colour profiles and whatever else the
file carried are gone. Replacing it updates the row; removing it deletes the row; deleting the account cascades.

## Workspace avatars

`inator_backend_kit.workspace_avatars` gives every workspace one square picture the same way: the same decoding,
crop, 256 px WebP without metadata, limits and refusals. Its owners and editors change and remove it; every member
sees it; to anyone else the workspace does not exist. The browser half ships in UI kit 2.8.0 (ui-kit #336, not merged
yet): `AvatarField kind="workspace"` on Settings → Workspace → General and `WorkspaceAvatar` in the workspace switcher
and chip. Until then an application passes `upload` (`useAvatarUpload` with `path: "/workspaces/<id>/avatar"`) and
`url` to the existing `AvatarField`.

1. The table, and its migration:

   ```python
   from inator_backend_kit.avatar_models import WorkspaceAvatarMixin

   class WorkspaceAvatar(WorkspaceAvatarMixin, Base):
       __tablename__ = "workspace_avatars"
   ```

   `inator_backend_kit.avatar_models` loads no FastAPI; `inator_backend_kit.workspace_avatars`
   exports the same mixin.

   ```python
   op.create_table(
       "workspace_avatars",
       sa.Column("workspace_id", sa.Uuid(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True),
       sa.Column("image", sa.LargeBinary(), nullable=False),
       sa.Column("sha256", sa.String(64), nullable=False),
       sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
       sa.CheckConstraint("length(image) BETWEEN 1 AND 262144", name="ck_workspace_avatars_image_size"),
   )
   ```

2. The payloads: `create_workspace_dependency_bundle(..., workspace_avatar_model=WorkspaceAvatar)`. Every workspace
   in `/auth/me` and `GET /workspaces` then has `avatar`, its picture's URL or null. (By hand:
   `WorkspaceConfig(avatar_model=...)`, `make_workspace_me_extra(W, M, avatar_model=...)`.) An application's own
   workspace answers take theirs from `await workspace_avatar_urls(db, WorkspaceAvatar, workspace_ids)`.
3. The routes, under the API prefix, with the browser session's workspace config:

   ```python
   app.include_router(create_workspace_avatar_router(WorkspaceAvatarRouterConfig(
       model=WorkspaceAvatar, workspaces=bundle.jwt_config,
   )), prefix="/api")
   ```

### Routes

- `PUT /workspaces/{workspace_id}/avatar` — the same form as `PUT /auth/avatar`.
  → `{"avatar": "/api/workspaces/<id>/avatar/<version>"}`. 403 `workspace_read_only` for a viewer, 404
  `workspace_not_found` for a workspace the caller is not a member of (or none), both before the upload is read
  (403 `workspace_role_invalid` for a membership role the kit does not know, as on the workspace dependency);
  413, 422 and 429 as for an account's picture.
- `DELETE /workspaces/{workspace_id}/avatar` — 204, also without a picture; 403 and 404 as above.
- `GET /workspaces/{workspace_id}/avatar/{version}` — `image/webp`, `immutable`, to any member; 404
  `avatar.not_found` for an old version, no picture, or a caller who is not a member.
- An API token acts only on the workspace it is bound to: another one is 403 `workspace_mismatch`.

A change re-reads the caller's role in its own transaction (`FOR SHARE` on PostgreSQL), so a member demoted while
the picture was being decoded cannot write it. Deleting the workspace cascades.
