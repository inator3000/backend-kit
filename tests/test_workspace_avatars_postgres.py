"""Workspace avatars on PostgreSQL, where two first uploads can race and the
role is read under a lock.

Two owners or an owner's two tabs send a workspace's first picture at once:
both must answer 200 and one row must remain, never a 500 from the primary
key; the role read takes ``FOR SHARE``, which SQLite never compiles. Skipped
unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL
whose user may create databases; the ``postgres-release-gate`` job sets it
and fails if the module is skipped.
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from inator_backend_kit.request_body_limits import install_request_body_limits
from inator_backend_kit.testing import asgi_client
from inator_backend_kit.workspace_avatars import WorkspaceAvatarRouterConfig, create_workspace_avatar_router
from inator_backend_kit.workspaces import WorkspaceConfig
from tests.test_avatars_postgres import POSTGRES_URL, WRITE_DELAY_SECONDS, scratch_database
from tests.test_workspace_avatars import (
    EDITOR,
    HOME,
    OWNER,
    VIEWER,
    Base,
    Membership,
    User,
    Workspace,
    WorkspaceAvatar,
    form,
    jpeg,
)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@pytest.mark.asyncio
async def test_two_first_uploads_at_once_both_answer_and_leave_one_picture() -> None:
    async with scratch_database() as url:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
                await connection.execute(
                    text(
                        "CREATE FUNCTION slow_avatar_write() RETURNS trigger LANGUAGE plpgsql "
                        f"AS $$ BEGIN PERFORM pg_sleep({WRITE_DELAY_SECONDS}); RETURN NEW; END $$"
                    )
                )
                await connection.execute(
                    text(
                        "CREATE TRIGGER slow_avatar_write BEFORE INSERT ON workspace_avatars "
                        "FOR EACH ROW EXECUTE FUNCTION slow_avatar_write()"
                    )
                )
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            async with sessions() as db:
                db.add_all([User(id=OWNER, username="owner"), User(id=EDITOR, username="editor"),
                            User(id=VIEWER, username="viewer")])
                await db.flush()
                db.add(Workspace(id=HOME, name="Home", kind="shared"))
                await db.flush()
                db.add_all([
                    Membership(workspace_id=HOME, user_id=OWNER, role="owner"),
                    Membership(workspace_id=HOME, user_id=EDITOR, role="editor"),
                    Membership(workspace_id=HOME, user_id=VIEWER, role="viewer"),
                ])
                await db.commit()

            async def get_db():
                async with sessions() as db:
                    yield db

            async def current_user(x_user: str = Header(), db=Depends(get_db)):
                user = await db.get(User, UUID(x_user))
                if user is None:
                    raise HTTPException(401)
                return user

            app = FastAPI()
            install_request_body_limits(app)
            app.include_router(
                create_workspace_avatar_router(WorkspaceAvatarRouterConfig(
                    model=WorkspaceAvatar,
                    workspaces=WorkspaceConfig(
                        workspace_model=Workspace, membership_model=Membership,
                        get_db=get_db, get_current_user=current_user,
                    ),
                )),
                prefix="/api",
            )

            async def put(user: UUID, width: int):
                async with asgi_client(app, headers={"X-User": str(user)}) as http:
                    return await http.put(
                        f"/api/workspaces/{HOME}/avatar",
                        files={"file": ("logo.jpg", jpeg(width, 200), "image/jpeg")},
                        data=form(),
                    )

            answers = await asyncio.gather(put(OWNER, 300), put(EDITOR, 400))
            assert [answer.status_code for answer in answers] == [200, 200], [
                answer.text for answer in answers
            ]
            refused = await put(VIEWER, 300)
            assert refused.status_code == 403
            async with sessions() as db:
                assert await db.scalar(select(func.count()).select_from(WorkspaceAvatar)) == 1
                stored = await db.scalar(select(WorkspaceAvatar.sha256))
            assert any(answer.json()["avatar"].endswith(stored[:16]) for answer in answers)
        finally:
            await engine.dispose()
