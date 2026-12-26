"""Workspace management through its routes, as Settings → Workspace drives
them: making a workspace, its members' roles, removing and leaving, deleting,
and invite links. The rules under test are the ones a member sees: a
non-owner cannot manage members, a workspace keeps an owner, a personal
workspace stays its owner's, a link is good once."""

from __future__ import annotations

import asyncio

import anyio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from sqlalchemy import DateTime, ForeignKey, String, Uuid, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.dependency_error_responses import install_dependency_error_responses
from inator_backend_kit.errors import ConflictError
from inator_backend_kit.models import (
    UUIDv7PrimaryKeyMixin,
    UUIDv7UserWorkspaceMixin,
    UUIDv7WorkspaceMembershipMixin,
    WorkspaceOwnedMixin,
)
from inator_backend_kit.request_auth import set_request_auth_context
from inator_backend_kit.testing import asgi_client, sqlite_test_engine
from inator_backend_kit.workspace_management import (
    UUIDv7UserWorkspaceInviteMixin,
    WorkspaceManagement,
    WorkspaceManagementConfig,
    create_workspace_management_router,
)
from inator_backend_kit.workspaces import WorkspaceConfig, create_workspaces_router

OWNER = UUID("01900000-0000-7000-8000-000000000001")
EDITOR = UUID("01900000-0000-7000-8000-000000000002")
VIEWER = UUID("01900000-0000-7000-8000-000000000003")
STRANGER = UUID("01900000-0000-7000-8000-000000000004")
SHARED = UUID("01900000-0000-7000-8000-0000000000a1")
OWNERS_OWN = UUID("01900000-0000-7000-8000-0000000000a2")


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    default_workspace_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("workspaces.id", ondelete="SET NULL", use_alter=True), nullable=True
    )


class Workspace(UUIDv7UserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(UUIDv7WorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class WorkspaceInvite(UUIDv7UserWorkspaceInviteMixin, Base):
    __tablename__ = "workspace_invites"


class Recipe(UUIDv7PrimaryKeyMixin, WorkspaceOwnedMixin, Base):
    __tablename__ = "recipes"
    title: Mapped[str] = mapped_column(String(64))


@pytest_asyncio.fixture
async def app(tmp_path):
    engine = sqlite_test_engine(tmp_path / "workspace-management.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add_all([User(id=user, username=name) for user, name in (
            (OWNER, "owner"), (EDITOR, "editor"), (VIEWER, "viewer"), (STRANGER, "stranger"),
        )])
        await db.flush()
        db.add_all([
            Workspace(id=SHARED, name="Kitchen", kind="shared"),
            Workspace(id=OWNERS_OWN, name="Owner's", kind="personal", personal_owner_user_id=OWNER),
        ])
        await db.flush()
        db.add_all([
            Membership(workspace_id=SHARED, user_id=OWNER, role="owner"),
            Membership(workspace_id=SHARED, user_id=EDITOR, role="editor"),
            Membership(workspace_id=SHARED, user_id=VIEWER, role="viewer"),
            Membership(workspace_id=OWNERS_OWN, user_id=OWNER, role="owner"),
            Recipe(workspace_id=SHARED, title="Soup"),
        ])
        await db.commit()
        await db.execute(update(User).where(User.id == EDITOR).values(default_workspace_id=SHARED))
        await db.commit()

    async def get_db():
        async with sessions() as db:
            yield db

    # ``X-Token-Workspace`` stands for an API token bound to that workspace.
    async def current_user(
        request: Request,
        x_user: str | None = Header(default=None),
        x_token_workspace: str | None = Header(default=None),
        db=Depends(get_db),
    ):
        user = await db.get(User, UUID(x_user)) if x_user else None
        if user is None:
            raise HTTPException(401, "Not signed in")
        if x_token_workspace is not None:
            token = SimpleNamespace(workspace_id=UUID(x_token_workspace))
            set_request_auth_context(request, kind="api_token", user=user, api_token=token)
        else:
            set_request_auth_context(request, kind="jwt", user=user)
        return user

    hooks = SimpleNamespace(created=[], removed=[], after_delete=[], after_removed=[])

    async def on_create(db, workspace, membership):
        hooks.created.append((workspace.name, membership.user_id))

    async def on_member_removed(db, workspace_id, user_id):
        hooks.removed.append((workspace_id, user_id))

        async def after():
            # Runs once the removal committed: another session no longer finds them.
            async with sessions() as check:
                still = (
                    await check.execute(
                        select(Membership.role).where(
                            Membership.workspace_id == workspace_id, Membership.user_id == user_id
                        )
                    )
                ).scalar_one_or_none()
            hooks.after_removed.append((workspace_id, user_id, still))

        return after

    async def before_delete(db, workspace):
        name = workspace.name

        async def after():
            # Runs once the delete committed: the workspace is gone by then.
            async with sessions() as check:
                hooks.after_delete.append((name, await check.get(Workspace, SHARED)))

        return after

    workspaces = WorkspaceConfig(
        workspace_model=Workspace, membership_model=Membership, get_db=get_db, get_current_user=current_user
    )
    application = FastAPI()
    install_dependency_error_responses(application)
    application.include_router(create_workspaces_router(workspaces), prefix="/api")
    application.include_router(
        create_workspace_management_router(WorkspaceManagementConfig(
            workspaces=workspaces,
            user_model=User,
            invite_model=WorkspaceInvite,
            on_create=on_create,
            on_member_removed=on_member_removed,
            before_delete=before_delete,
        )),
        prefix="/api",
    )
    application.state.sessions = sessions
    application.state.hooks = hooks
    application.state.workspaces = workspaces
    yield application
    await engine.dispose()


def client(app, user: UUID, *, token_workspace: UUID | None = None):
    headers = {"X-User": str(user)}
    if token_workspace is not None:
        headers["X-Token-Workspace"] = str(token_workspace)
    return asgi_client(app, headers=headers)


def code_of(response) -> str:
    return response.json()["detail"]["code"]


async def role_of(app, user: UUID, workspace: UUID = SHARED) -> str | None:
    async with app.state.sessions() as db:
        return (
            await db.execute(
                select(Membership.role).where(Membership.workspace_id == workspace, Membership.user_id == user)
            )
        ).scalar_one_or_none()


@pytest.mark.asyncio
async def test_a_new_workspace_is_shared_with_its_maker_the_owner_and_listed(app):
    async with client(app, EDITOR) as http:
        made = await http.post("/api/workspaces", json={"name": "  Cabin  "})
        assert made.status_code == 201
        body = made.json()
        assert (body["name"], body["kind"], body["role"]) == ("Cabin", "shared", "owner")
        listed = (await http.get("/api/workspaces")).json()["workspaces"]
    assert body["id"] in {row["id"] for row in listed}
    assert app.state.hooks.created == [("Cabin", EDITOR)]
    async with client(app, EDITOR) as http:
        assert (await http.post("/api/workspaces", json={"name": "   "})).status_code == 422


@pytest.mark.asyncio
async def test_the_detail_lists_members_with_what_the_caller_may_do(app):
    async with client(app, OWNER) as http:
        owners = (await http.get(f"/api/workspaces/{SHARED}")).json()
    by_name = {member["username"]: member for member in owners["members"]}
    assert by_name["editor"]["can_remove"] and by_name["editor"]["can_change_role"]
    # The only owner: neither removed nor demoted, and they cannot leave.
    assert not by_name["owner"]["can_change_role"]
    assert by_name["owner"]["reasons"]["change_role"].startswith("The only owner")
    assert owners["leave_blocked"] == "last_owner"
    assert owners["delete_blocked"] is None

    async with client(app, VIEWER) as http:
        viewers = (await http.get(f"/api/workspaces/{SHARED}")).json()
    assert not any(member["can_remove"] or member["can_change_role"] for member in viewers["members"])
    assert viewers["delete_blocked"] == "not_owner"
    assert viewers["leave_blocked"] is None

    async with client(app, STRANGER) as http:
        refused = await http.get(f"/api/workspaces/{SHARED}")
    assert refused.status_code == 404 and code_of(refused) == "workspace_not_found"


@pytest.mark.asyncio
async def test_a_non_owner_cannot_manage_members_rename_or_invite(app):
    async with client(app, EDITOR) as http:
        responses = [
            await http.patch(f"/api/workspaces/{SHARED}/members/{VIEWER}", json={"role": "editor"}),
            await http.delete(f"/api/workspaces/{SHARED}/members/{VIEWER}"),
            await http.patch(f"/api/workspaces/{SHARED}", json={"name": "Mine"}),
            await http.post(f"/api/workspaces/{SHARED}/invites", json={}),
            await http.request("DELETE", f"/api/workspaces/{SHARED}", json={"confirm_name": "Kitchen"}),
        ]
    assert [(r.status_code, code_of(r)) for r in responses] == [(403, "workspace_owner_required")] * 5
    assert await role_of(app, VIEWER) == "viewer"


@pytest.mark.asyncio
async def test_an_owner_changes_roles_but_the_workspace_keeps_an_owner(app):
    async with client(app, OWNER) as http:
        demote_self = await http.patch(f"/api/workspaces/{SHARED}/members/{OWNER}", json={"role": "editor"})
        assert demote_self.status_code == 409 and code_of(demote_self) == "workspace_last_owner"
        promoted = await http.patch(f"/api/workspaces/{SHARED}/members/{EDITOR}", json={"role": "owner"})
        assert promoted.status_code == 200 and promoted.json()["role"] == "owner"
        # Two owners now: the first may step down.
        stepped = await http.patch(f"/api/workspaces/{SHARED}/members/{OWNER}", json={"role": "viewer"})
        assert stepped.status_code == 200
        # A personal workspace's owner stays its owner.
        personal = await http.patch(f"/api/workspaces/{OWNERS_OWN}/members/{OWNER}", json={"role": "viewer"})
    assert (personal.status_code, code_of(personal)) == (409, "workspace_personal")
    assert await role_of(app, OWNER, OWNERS_OWN) == "owner"
    assert await role_of(app, OWNER) == "viewer"


@pytest.mark.asyncio
async def test_a_personal_workspace_owner_is_never_demoted_or_removed(app):
    async with app.state.sessions() as db:
        db.add(Membership(workspace_id=OWNERS_OWN, user_id=EDITOR, role="owner"))
        await db.commit()
    async with client(app, EDITOR) as http:
        demote = await http.patch(f"/api/workspaces/{OWNERS_OWN}/members/{OWNER}", json={"role": "viewer"})
        remove = await http.delete(f"/api/workspaces/{OWNERS_OWN}/members/{OWNER}")
    assert [(r.status_code, code_of(r)) for r in (demote, remove)] == [(409, "workspace_personal")] * 2
    async with client(app, OWNER) as http:
        leave = await http.delete(f"/api/workspaces/{OWNERS_OWN}/members/{OWNER}")
    assert (leave.status_code, code_of(leave)) == (409, "workspace_personal")
    assert await role_of(app, OWNER, OWNERS_OWN) == "owner"


@pytest.mark.asyncio
async def test_removing_and_leaving_drop_the_membership_and_its_default(app):
    async with client(app, OWNER) as http:
        last = await http.delete(f"/api/workspaces/{SHARED}/members/{OWNER}")
        assert (last.status_code, code_of(last)) == (409, "workspace_last_owner")
        removed = await http.delete(f"/api/workspaces/{SHARED}/members/{EDITOR}")
        assert removed.status_code == 200
        missing = await http.delete(f"/api/workspaces/{SHARED}/members/{STRANGER}")
        assert (missing.status_code, code_of(missing)) == (404, "workspace_member_not_found")
    async with client(app, VIEWER) as http:
        assert (await http.delete(f"/api/workspaces/{SHARED}/members/{VIEWER}")).status_code == 200
    assert await role_of(app, EDITOR) is None and await role_of(app, VIEWER) is None
    async with app.state.sessions() as db:
        assert (await db.get(User, EDITOR)).default_workspace_id is None
    assert app.state.hooks.removed == [(SHARED, EDITOR), (SHARED, VIEWER)]
    # What the hook handed back ran after each commit, never for a refusal.
    assert app.state.hooks.after_removed == [(SHARED, EDITOR, None), (SHARED, VIEWER, None)]
    async with client(app, EDITOR) as http:
        assert (await http.get(f"/api/workspaces/{SHARED}")).status_code == 404


def _blocking_after(events):
    started, finish, finished = events

    async def after():
        started.set()
        await finish.wait()
        finished.set()

    return after


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["remove", "delete"])
async def test_the_work_after_a_change_finishes_when_the_request_is_cancelled(app, change):
    events = (asyncio.Event(), asyncio.Event(), asyncio.Event())
    started, finish, finished = events

    async def on_member_removed(db, workspace_id, user_id):
        return _blocking_after(events)

    async def before_delete(db, workspace):
        return _blocking_after(events)

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces,
        user_model=User,
        on_member_removed=on_member_removed,
        before_delete=before_delete,
    )
    async with app.state.sessions() as db:
        service = WorkspaceManagement(db, cfg)
        work = (
            service.remove_member(OWNER, SHARED, EDITOR)
            if change == "remove"
            else service.delete(OWNER, SHARED, "Kitchen")
        )
        request = asyncio.create_task(work)
        await started.wait()
        request.cancel()
        await asyncio.sleep(0)
        # The change committed: what it left outside the database goes on.
        assert not request.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert finished.is_set()
    assert await role_of(app, EDITOR) is None


@pytest.mark.asyncio
async def test_the_work_after_a_removal_finishes_when_an_anyio_scope_cancels_the_request(app):
    events = (asyncio.Event(), asyncio.Event(), asyncio.Event())
    started, finish, finished = events

    async def on_member_removed(db, workspace_id, user_id):
        return _blocking_after(events)

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces, user_model=User, on_member_removed=on_member_removed
    )
    async with app.state.sessions() as db:
        service = WorkspaceManagement(db, cfg)
        scope = anyio.CancelScope()

        async def request():
            with scope:
                await service.remove_member(OWNER, SHARED, EDITOR)

        async def cancel_then_release():
            await started.wait()
            scope.cancel()
            await asyncio.sleep(0.01)
            # Cancelled from its scope, the work still runs: nothing ended it.
            assert not finished.is_set()
            finish.set()

        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                group.start_soon(request)
                group.start_soon(cancel_then_release)
    assert finished.is_set()
    assert await role_of(app, EDITOR) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_error_of_the_work_after_a_removal_reaches_the_caller(app, cancelled):
    started, finish = asyncio.Event(), asyncio.Event()

    async def on_member_removed(db, workspace_id, user_id):
        async def after():
            started.set()
            await finish.wait()
            raise RuntimeError("the live hub is gone")

        return after

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces, user_model=User, on_member_removed=on_member_removed
    )
    async with app.state.sessions() as db:
        request = asyncio.create_task(WorkspaceManagement(db, cfg).remove_member(OWNER, SHARED, EDITOR))
        await started.wait()
        finish.set()
        if cancelled:
            # In the same tick: the work fails while the cancellation arrives.
            request.cancel()
        # The work's own error wins over a pending cancellation.
        with pytest.raises(RuntimeError, match="the live hub is gone"):
            await request
    # The removal itself committed before the work ran.
    assert await role_of(app, EDITOR) is None


@pytest.mark.asyncio
async def test_deleting_takes_the_name_typed_exactly_and_everything_in_it(app):
    async with client(app, OWNER) as http:
        personal = await http.request("DELETE", f"/api/workspaces/{OWNERS_OWN}", json={"confirm_name": "Owner's"})
        assert (personal.status_code, code_of(personal)) == (409, "workspace_personal")
        typo = await http.request("DELETE", f"/api/workspaces/{SHARED}", json={"confirm_name": "kitchen"})
        assert (typo.status_code, code_of(typo)) == (400, "workspace_confirm_mismatch")
        done = await http.request("DELETE", f"/api/workspaces/{SHARED}", json={"confirm_name": "Kitchen"})
        assert done.status_code == 200
    async with app.state.sessions() as db:
        assert await db.get(Workspace, SHARED) is None
        assert (await db.execute(select(Recipe))).scalars().all() == []
        assert (await db.get(User, EDITOR)).default_workspace_id is None
    assert app.state.hooks.after_delete == [("Kitchen", None)]


@pytest.mark.asyncio
async def test_an_invite_link_joins_once_in_its_role(app):
    async with client(app, OWNER) as http:
        made = await http.post(
            f"/api/workspaces/{SHARED}/invites", json={"role": "viewer", "note": "for Sam", "expires_in_days": 1}
        )
        assert made.status_code == 201
        code = made.json()["code"]
        pending = (await http.get(f"/api/workspaces/{SHARED}")).json()["invites"]
        assert [(one["role"], one["note"], one["created_by"]) for one in pending] == [("viewer", "for Sam", "owner")]
        assert "code" not in pending[0]
        refused = await http.post(f"/api/workspaces/{SHARED}/invites", json={"role": "owner"})
        assert refused.status_code == 422
    async with client(app, EDITOR) as http:
        assert (await http.get(f"/api/workspaces/{SHARED}")).json()["invites"] == []
    async with client(app, STRANGER) as http:
        preview = (await http.get(f"/api/workspace-invites/{code}")).json()
        assert (preview["workspace_name"], preview["role"], preview["invited_by"]) == ("Kitchen", "viewer", "owner")
        assert preview["already_member"] is False
        joined = await http.post(f"/api/workspace-invites/{code}/accept")
        assert joined.status_code == 200 and joined.json()["role"] == "viewer"
        again = await http.post(f"/api/workspace-invites/{code}/accept")
    assert (again.status_code, code_of(again)) == (404, "workspace_invite_not_found")
    assert await role_of(app, STRANGER) == "viewer"


@pytest.mark.asyncio
async def test_a_revoked_expired_or_unknown_link_answers_the_same(app):
    async with client(app, OWNER) as http:
        revoked = (await http.post(f"/api/workspaces/{SHARED}/invites", json={})).json()
        assert (await http.delete(f"/api/workspaces/{SHARED}/invites/{revoked['id']}")).status_code == 200
        expired = (await http.post(f"/api/workspaces/{SHARED}/invites", json={})).json()
        member = (await http.post(f"/api/workspaces/{SHARED}/invites", json={})).json()
    async with app.state.sessions() as db:
        await db.execute(
            update(WorkspaceInvite)
            .where(WorkspaceInvite.id == UUID(expired["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()
    async with client(app, STRANGER) as http:
        for code in (revoked["code"], expired["code"], "not-a-code"):
            response = await http.post(f"/api/workspace-invites/{code}/accept")
            assert (response.status_code, code_of(response)) == (404, "workspace_invite_not_found")
    async with client(app, EDITOR) as http:
        already = await http.post(f"/api/workspace-invites/{member['code']}/accept")
    assert (already.status_code, code_of(already)) == (409, "workspace_already_member")
    assert await role_of(app, STRANGER) is None


async def _second_owner_with_an_invite(app) -> str:
    """EDITOR, made an owner, hands out a link; OWNER stays the other owner."""

    async with client(app, OWNER) as http:
        promoted = await http.patch(f"/api/workspaces/{SHARED}/members/{EDITOR}", json={"role": "owner"})
        assert promoted.status_code == 200
    async with client(app, EDITOR) as http:
        return (await http.post(f"/api/workspaces/{SHARED}/invites", json={"role": "editor"})).json()["code"]


async def _set_disabled(app, user: UUID, at: datetime | None) -> None:
    async with app.state.sessions() as db:
        await db.execute(update(User).where(User.id == user).values(disabled_at=at))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "change"),
    [(OWNER, None), (EDITOR, None), (OWNER, "editor"), (OWNER, "viewer")],
    ids=["removed", "left", "now-editor", "now-viewer"],
)
async def test_a_former_owners_links_let_nobody_in(app, caller, change):
    code = await _second_owner_with_an_invite(app)
    async with client(app, OWNER) as http:
        kept = (await http.post(f"/api/workspaces/{SHARED}/invites", json={"role": "viewer"})).json()["code"]
    async with client(app, caller) as http:
        member = f"/api/workspaces/{SHARED}/members/{EDITOR}"
        ended = await (http.delete(member) if change is None else http.patch(member, json={"role": change}))
        assert ended.status_code == 200

    async with client(app, STRANGER) as http:
        preview = await http.get(f"/api/workspace-invites/{code}")
        joined = await http.post(f"/api/workspace-invites/{code}/accept")
    assert [(r.status_code, code_of(r)) for r in (preview, joined)] == [(404, "workspace_invite_not_found")] * 2
    assert await role_of(app, STRANGER) is None

    # Being an owner again does not bring the old link back, whether through the
    # route or because the application itself added them as one.
    if change is None:
        async with app.state.sessions() as db:
            db.add(Membership(workspace_id=SHARED, user_id=EDITOR, role="owner"))
            await db.commit()
    else:
        async with client(app, OWNER) as http:
            again = await http.patch(f"/api/workspaces/{SHARED}/members/{EDITOR}", json={"role": "owner"})
            assert again.status_code == 200
    async with client(app, STRANGER) as http:
        assert (await http.post(f"/api/workspace-invites/{code}/accept")).status_code == 404

    # The other owner's link is untouched.
    async with client(app, STRANGER) as http:
        assert (await http.post(f"/api/workspace-invites/{kept}/accept")).status_code == 200


@pytest.mark.asyncio
async def test_a_former_owners_link_in_another_workspace_still_works(app):
    async with client(app, EDITOR) as http:
        other = (await http.post("/api/workspaces", json={"name": "Garage"})).json()["id"]
        code = (await http.post(f"/api/workspaces/{other}/invites", json={"role": "viewer"})).json()["code"]
    await _second_owner_with_an_invite(app)
    async with client(app, OWNER) as http:
        assert (await http.delete(f"/api/workspaces/{SHARED}/members/{EDITOR}")).status_code == 200
    async with client(app, STRANGER) as http:
        joined = await http.post(f"/api/workspace-invites/{code}/accept")
    assert (joined.status_code, joined.json()["name"]) == (200, "Garage")


@pytest.mark.asyncio
async def test_a_disabled_owners_link_waits_until_the_account_is_enabled_again(app):
    code = await _second_owner_with_an_invite(app)
    await _set_disabled(app, EDITOR, datetime.now(UTC))
    async with client(app, STRANGER) as http:
        preview = await http.get(f"/api/workspace-invites/{code}")
        refused = await http.post(f"/api/workspace-invites/{code}/accept")
    assert [(r.status_code, code_of(r)) for r in (preview, refused)] == [(404, "workspace_invite_not_found")] * 2
    assert await role_of(app, STRANGER) is None
    async with client(app, OWNER) as http:
        assert (await http.get(f"/api/workspaces/{SHARED}")).json()["invites"] == []

    await _set_disabled(app, EDITOR, None)
    async with client(app, OWNER) as http:
        assert len((await http.get(f"/api/workspaces/{SHARED}")).json()["invites"]) == 1
    async with client(app, STRANGER) as http:
        assert (await http.post(f"/api/workspace-invites/{code}/accept")).status_code == 200


@pytest.mark.asyncio
async def test_a_link_from_before_its_maker_lost_the_role_is_refused_and_not_listed(app):
    """A row an earlier release left behind: its maker is no owner now, or is gone."""

    code = await _second_owner_with_an_invite(app)
    # Owning another workspace, as everyone owns their personal one, counts for nothing here.
    async with client(app, EDITOR) as http:
        assert (await http.post("/api/workspaces", json={"name": "Garage"})).status_code == 201
    async with client(app, OWNER) as http:
        gone = (await http.post(f"/api/workspaces/{SHARED}/invites", json={})).json()
    async with app.state.sessions() as db:
        await db.execute(
            update(Membership)
            .where(Membership.workspace_id == SHARED, Membership.user_id == EDITOR)
            .values(role="editor")
        )
        await db.execute(
            update(WorkspaceInvite)
            .where(WorkspaceInvite.id == UUID(gone["id"]))
            .values(created_by_user_id=None)
        )
        await db.commit()
    async with client(app, STRANGER) as http:
        for old in (code, gone["code"]):
            refused = await http.post(f"/api/workspace-invites/{old}/accept")
            assert (refused.status_code, code_of(refused)) == (404, "workspace_invite_not_found")
    async with client(app, OWNER) as http:
        assert (await http.get(f"/api/workspaces/{SHARED}")).json()["invites"] == []


@pytest.mark.asyncio
async def test_an_api_token_manages_no_workspace(app):
    async with client(app, OWNER, token_workspace=SHARED) as http:
        responses = [
            await http.post("/api/workspaces", json={"name": "Bot"}),
            await http.get(f"/api/workspaces/{SHARED}"),
            await http.delete(f"/api/workspaces/{SHARED}/members/{EDITOR}"),
        ]
    assert [(r.status_code, code_of(r)) for r in responses] == [(403, "workspace_management_browser_only")] * 3
    assert await role_of(app, EDITOR) == "editor"


@pytest.mark.asyncio
async def test_a_name_or_note_a_database_cannot_store_is_refused_by_name(app):
    # PostgreSQL refuses NUL in text: a name or note that passed validation
    # failed its insert with a 500. The kit's text policy answers 422 naming
    # the field, before anything is written; a name and a note are one line.
    # (A lone surrogate never parses as a JSON string, as before.)
    async with client(app, OWNER) as http:

        async def where(method: str, path: str, body: dict) -> tuple[int, list, str]:
            sent = await http.request(method, path, json=body)
            error = sent.json()["detail"][0]
            return sent.status_code, error["loc"], error["type"]

        refused = []
        for value in ("Ca\x00bin", "Ca\nbin"):
            refused.append(await where("POST", "/api/workspaces", {"name": value}))
            refused.append(
                await where("PATCH", f"/api/workspaces/{SHARED}", {"name": value})
            )
            refused.append(
                await where(
                    "POST", f"/api/workspaces/{SHARED}/invites", {"note": value}
                )
            )
        refused.append(
            await where(
                "DELETE", f"/api/workspaces/{SHARED}", {"confirm_name": "Kit\x00chen"}
            )
        )
        names = [
            workspace["name"]
            for workspace in (await http.get("/api/workspaces")).json()["workspaces"]
        ]
    nul, line = "text_unstorable", "text_not_single_line"
    assert refused == [
        (422, ["body", "name"], nul),
        (422, ["body", "name"], nul),
        (422, ["body", "note"], nul),
        (422, ["body", "name"], line),
        (422, ["body", "name"], line),
        (422, ["body", "note"], line),
        (422, ["body", "confirm_name"], nul),
    ]
    assert sorted(names) == ["Kitchen", "Owner's"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("caller", "member"), [(OWNER, EDITOR), (EDITOR, EDITOR)])
async def test_before_member_removed_sees_the_member_and_may_refuse(app, caller, member):
    # An owner removing an editor, and the editor leaving: the hook runs in the
    # removal's transaction while the membership still exists (rows that
    # reference it can be handed on first), with who asked for it.
    seen = []

    async def before_member_removed(db, workspace_id, user_id, actor_id):
        role = (
            await db.execute(
                select(Membership.role).where(
                    Membership.workspace_id == workspace_id, Membership.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        seen.append((workspace_id, user_id, actor_id, role))

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces,
        user_model=User,
        before_member_removed=before_member_removed,
    )
    async with app.state.sessions() as db:
        await WorkspaceManagement(db, cfg).remove_member(caller, SHARED, member)
    assert seen == [(SHARED, member, caller, "editor")]
    assert await role_of(app, member) is None


@pytest.mark.asyncio
async def test_a_refusal_from_before_member_removed_keeps_the_member(app):
    async def before_member_removed(db, workspace_id, user_id, actor_id):
        raise ConflictError("member_owns_things", "Hand them on first")

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces,
        user_model=User,
        before_member_removed=before_member_removed,
    )
    async with app.state.sessions() as db:
        with pytest.raises(ConflictError) as refused:
            await WorkspaceManagement(db, cfg).remove_member(OWNER, SHARED, EDITOR)
    assert refused.value.code == "member_owns_things"
    assert await role_of(app, EDITOR) == "editor"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller", "member", "keeps"),
    [
        (EDITOR, VIEWER, "viewer"),  # a non-owner removing someone else
        (OWNER, OWNER, "owner"),  # the workspace's last owner leaving
    ],
)
async def test_before_member_removed_is_not_asked_when_the_kit_refuses(app, caller, member, keeps):
    # The kit's own refusals come first.
    calls = []

    async def before_member_removed(db, workspace_id, user_id, actor_id):
        calls.append(user_id)

    cfg = WorkspaceManagementConfig(
        workspaces=app.state.workspaces,
        user_model=User,
        before_member_removed=before_member_removed,
    )
    async with app.state.sessions() as db:
        with pytest.raises(HTTPException):
            await WorkspaceManagement(db, cfg).remove_member(caller, SHARED, member)
    assert calls == []
    assert await role_of(app, member) == keeps
