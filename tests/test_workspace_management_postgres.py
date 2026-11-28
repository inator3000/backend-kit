"""Workspace management on PostgreSQL, where an invite accepted while its
workspace is being deleted must not deadlock.

The delete locks the workspace row and then cascades into the invite; an
accept that locked the invite first and then reached the workspace through
its membership's foreign key would wait on the delete while the delete waits
on it (``deadlock detected``, a 500). Every command takes the workspace row
first. Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
postgresql+asyncpg URL whose user may create databases; the
``postgres-release-gate`` job sets it and fails if the module is skipped.
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.dependency_error_responses import install_dependency_error_responses
from inator_backend_kit.request_auth import set_request_auth_context
from inator_backend_kit.testing import asgi_client
from inator_backend_kit.workspace_management import (
    WorkspaceManagementConfig,
    create_workspace_management_router,
)
from inator_backend_kit.workspaces import WorkspaceConfig
from tests.test_avatars_postgres import POSTGRES_URL, scratch_database
from tests.test_workspace_management import (
    EDITOR,
    OWNER,
    SHARED,
    STRANGER,
    Base,
    Membership,
    User,
    Workspace,
    WorkspaceInvite,
)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("who", "request_during_delete", "refusal"),
    [
        # A link accepted while its workspace goes: refused, not deadlocked.
        (STRANGER, lambda code: ("POST", f"/api/workspace-invites/{code}/accept", None),
         "workspace_invite_not_found"),
        # A second owner making a link meanwhile waits for the workspace row,
        # then finds no workspace (its insert would otherwise reach a row
        # being deleted).
        (EDITOR, lambda code: ("POST", f"/api/workspaces/{SHARED}/invites", {}),
         "workspace_not_found"),
    ],
    ids=["accept", "create-invite"],
)
async def test_a_request_during_its_workspaces_delete_is_refused_not_deadlocked(
    who, request_during_delete, refusal
) -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                db.add_all([User(id=user, username=name) for user, name in (
                    (OWNER, "owner"), (EDITOR, "editor"), (STRANGER, "stranger"),
                )])
                await db.flush()
                db.add(Workspace(id=SHARED, name="Kitchen", kind="shared"))
                await db.flush()
                db.add_all([
                    Membership(workspace_id=SHARED, user_id=OWNER, role="owner"),
                    # A second owner: the one who makes a link during the delete.
                    Membership(workspace_id=SHARED, user_id=EDITOR, role="owner"),
                ])
                await db.commit()

            async def get_db():
                async with sessions() as db:
                    yield db

            async def current_user(request: Request, x_user: str = Header(), db=Depends(get_db)):
                user = await db.get(User, UUID(x_user))
                if user is None:
                    raise HTTPException(401, "Not signed in")
                set_request_auth_context(request, kind="jwt", user=user)
                return user

            # The delete holds the workspace row here until the accept is under way.
            deleting = asyncio.Event()
            go_on = asyncio.Event()

            async def before_delete(db, workspace):
                deleting.set()
                await go_on.wait()
                return None

            workspaces = WorkspaceConfig(
                workspace_model=Workspace, membership_model=Membership,
                get_db=get_db, get_current_user=current_user,
            )
            app = FastAPI()
            install_dependency_error_responses(app)
            app.include_router(
                create_workspace_management_router(WorkspaceManagementConfig(
                    workspaces=workspaces, user_model=User, invite_model=WorkspaceInvite,
                    before_delete=before_delete,
                )),
                prefix="/api",
            )
            async with asgi_client(app, headers={"X-User": str(OWNER)}) as owner:
                code = (await owner.post(f"/api/workspaces/{SHARED}/invites", json={})).json()["code"]
                delete = asyncio.create_task(
                    owner.request("DELETE", f"/api/workspaces/{SHARED}", json={"confirm_name": "Kitchen"})
                )
                await asyncio.wait_for(deleting.wait(), 10)
                async with asgi_client(app, headers={"X-User": str(who)}) as other:
                    method, path, body = request_during_delete(code)
                    accept = asyncio.create_task(other.request(method, path, json=body))
                    # Long enough for the accept to reach its locks.
                    await asyncio.sleep(0.5)
                    go_on.set()
                    deleted, accepted = await asyncio.wait_for(asyncio.gather(delete, accept), 30)
            assert deleted.status_code == 200, deleted.text
            assert (accepted.status_code, accepted.json()["detail"]["code"]) == (
                404, refusal
            ), accepted.text
            async with sessions() as db:
                assert await db.get(Workspace, SHARED) is None
                left = (await db.execute(select(func.count()).select_from(Membership))).scalar_one()
                invites = (await db.execute(select(func.count()).select_from(WorkspaceInvite))).scalar_one()
            assert (left, invites) == (0, 0)
        finally:
            await engine.dispose()
