"""Workspace avatars: who may change a workspace's picture, who is served
it, what is refused, and where its URL shows up. Each test goes through the
routes, as a browser would."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from PIL import Image
from sqlalchemy import String, delete
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.avatars import AVATAR_EDGE, AVATAR_MAX_UPLOAD_BYTES
from inator_backend_kit.dependency_error_responses import install_dependency_error_responses
from inator_backend_kit.models import (
    UUIDv7PrimaryKeyMixin,
    UUIDv7UserWorkspaceMixin,
    UUIDv7WorkspaceMembershipMixin,
)
from inator_backend_kit.request_auth import set_request_auth_context
from inator_backend_kit.request_body_limits import install_request_body_limits
from inator_backend_kit.testing import asgi_client, sqlite_test_engine
from inator_backend_kit.workspace_avatars import (
    WorkspaceAvatarMixin,
    WorkspaceAvatarRouterConfig,
    create_workspace_avatar_router,
    workspace_avatar_urls,
)
from inator_backend_kit.workspaces import (
    WorkspaceConfig,
    create_workspaces_router,
    make_workspace_me_extra,
)

OWNER = UUID("01900000-0000-7000-8000-000000000001")
EDITOR = UUID("01900000-0000-7000-8000-000000000002")
VIEWER = UUID("01900000-0000-7000-8000-000000000003")
STRANGER = UUID("01900000-0000-7000-8000-000000000004")
HOME = UUID("01900000-0000-7000-8000-0000000000a1")
OTHER = UUID("01900000-0000-7000-8000-0000000000a2")


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))


class Workspace(UUIDv7UserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(UUIDv7WorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class WorkspaceAvatar(WorkspaceAvatarMixin, Base):
    __tablename__ = "workspace_avatars"


def jpeg(width: int = 300, height: int = 200, *, gps: bool = False, colour=(40, 40, 200)) -> bytes:
    image = Image.new("RGB", (width, height), colour)
    exif = Image.Exif()
    if gps:
        exif[0x010F] = "PhoneMaker"
        exif.get_ifd(0x8825).update({1: "N", 2: (50.0, 27.0, 0.0)})
    out = BytesIO()
    image.save(out, "JPEG", exif=exif.tobytes())
    return out.getvalue()


def form(x=0.0, y=0.0, w=1.0, h=1.0) -> dict[str, str]:
    return {"crop_x": str(x), "crop_y": str(y), "crop_w": str(w), "crop_h": str(h)}


@pytest_asyncio.fixture
async def app(tmp_path):
    engine = sqlite_test_engine(tmp_path / "workspace-avatars.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add_all([User(id=user, username=name) for user, name in (
            (OWNER, "owner"), (EDITOR, "editor"), (VIEWER, "viewer"), (STRANGER, "stranger"),
        )])
        await db.flush()
        db.add_all([
            Workspace(id=HOME, name="Home", kind="shared"),
            Workspace(id=OTHER, name="Other", kind="shared"),
        ])
        await db.flush()
        db.add_all([
            Membership(workspace_id=HOME, user_id=OWNER, role="owner"),
            Membership(workspace_id=HOME, user_id=EDITOR, role="editor"),
            Membership(workspace_id=HOME, user_id=VIEWER, role="viewer"),
            Membership(workspace_id=OTHER, user_id=STRANGER, role="owner"),
            Membership(workspace_id=OTHER, user_id=EDITOR, role="editor"),
        ])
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

    workspaces = WorkspaceConfig(
        workspace_model=Workspace,
        membership_model=Membership,
        get_db=get_db,
        get_current_user=current_user,
        avatar_model=WorkspaceAvatar,
    )
    me_extra = make_workspace_me_extra(Workspace, Membership, avatar_model=WorkspaceAvatar)
    application = FastAPI()
    install_request_body_limits(application)
    install_dependency_error_responses(application)
    application.include_router(
        create_workspace_avatar_router(WorkspaceAvatarRouterConfig(model=WorkspaceAvatar, workspaces=workspaces)),
        prefix="/api",
    )
    application.include_router(create_workspaces_router(workspaces), prefix="/api")

    @application.get("/api/auth/me")
    async def me(user=Depends(current_user), db=Depends(get_db)):
        return {"id": str(user.id), **(await me_extra(user, db))}

    application.state.sessions = sessions
    yield application
    await engine.dispose()


def client(app, user: UUID | None, *, token_workspace: UUID | None = None):
    headers = {"X-User": str(user)} if user else {}
    if token_workspace is not None:
        headers["X-Token-Workspace"] = str(token_workspace)
    return asgi_client(app, headers=headers or None)


async def upload(http, data: bytes, workspace: UUID = HOME, **crop):
    return await http.put(
        f"/api/workspaces/{workspace}/avatar",
        files={"file": ("logo.jpg", data, "image/jpeg")},
        data=form(**crop),
    )


async def listed_avatar(http, workspace: UUID = HOME) -> str | None:
    rows = (await http.get("/api/workspaces")).json()["workspaces"]
    return next(row["avatar"] for row in rows if row["id"] == str(workspace))


@pytest.mark.asyncio
async def test_an_owners_upload_is_served_square_and_stripped_to_every_member(app):
    async with client(app, OWNER) as http:
        response = await upload(http, jpeg(gps=True), x=0.1, w=0.6, h=0.9)
        assert response.status_code == 200
        url = response.json()["avatar"]
        assert url.startswith(f"/api/workspaces/{HOME}/avatar/")
    async with client(app, VIEWER) as http:
        served = await http.get(url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/webp"
    assert served.headers["x-content-type-options"] == "nosniff"
    picture = Image.open(BytesIO(served.content))
    assert picture.size == (AVATAR_EDGE, AVATAR_EDGE)
    assert not picture.getexif()
    assert b"PhoneMaker" not in served.content


@pytest.mark.asyncio
async def test_an_editor_may_change_and_remove_it(app):
    async with client(app, EDITOR) as http:
        response = await upload(http, jpeg())
        assert response.status_code == 200
        assert (await http.delete(f"/api/workspaces/{HOME}/avatar")).status_code == 204
        assert (await http.get(response.json()["avatar"])).status_code == 404


@pytest.mark.asyncio
async def test_a_viewer_may_see_it_but_neither_change_nor_remove_it(app):
    async with client(app, OWNER) as http:
        url = (await upload(http, jpeg())).json()["avatar"]
    async with client(app, VIEWER) as http:
        changed = await upload(http, jpeg(400, 400))
        # Refused before the upload is read: a file it never decodes answers the same.
        unread = await upload(http, b"<svg/>")
        removed = await http.delete(f"/api/workspaces/{HOME}/avatar")
        assert (await http.get(url)).status_code == 200
        assert await listed_avatar(http) == url
    for refused in (changed, unread, removed):
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "workspace_read_only"


@pytest.mark.asyncio
async def test_someone_outside_the_workspace_learns_nothing_about_it(app):
    async with client(app, OWNER) as http:
        url = (await upload(http, jpeg())).json()["avatar"]
    async with client(app, STRANGER) as http:
        served = await http.get(url)
        changed = await upload(http, jpeg())
        removed = await http.delete(f"/api/workspaces/{HOME}/avatar")
        missing = await upload(http, jpeg(), workspace=UUID(int=7))
        garbage = await http.put("/api/workspaces/not-an-id/avatar", data=form())
    assert served.status_code == 404
    assert served.json()["detail"]["code"] == "avatar.not_found"
    for refused in (changed, removed, missing, garbage):
        assert refused.status_code == 404
        assert refused.json()["detail"]["code"] == "workspace_not_found"
    async with client(app, OWNER) as http:
        assert (await http.get(url)).status_code == 200
    async with client(app, None) as http:
        assert (await http.get(url)).status_code == 401
        assert (await upload(http, jpeg())).status_code == 401


@pytest.mark.asyncio
async def test_an_api_token_acts_only_on_its_own_workspace(app):
    async with client(app, EDITOR, token_workspace=OTHER) as http:
        refused = await upload(http, jpeg(), workspace=HOME)
        allowed = await upload(http, jpeg(), workspace=OTHER)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "workspace_mismatch"
    assert allowed.status_code == 200
    async with client(app, EDITOR) as http:
        assert await listed_avatar(http, HOME) is None


@pytest.mark.parametrize(
    "data",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        b"<html><body>hi</body></html>",
        b"GIF89a\x01\x00\x01\x00\x00\x00\x00;",
        b"%PDF-1.4\n%%EOF",
    ],
)
@pytest.mark.asyncio
async def test_what_is_not_a_photo_is_refused_and_nothing_is_stored(app, data):
    async with client(app, OWNER) as http:
        response = await upload(http, data)
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "avatar.unsupported_type"
        assert await listed_avatar(http) is None


@pytest.mark.parametrize("crop", [{"x": 0.8, "w": 0.5}, {"w": float("nan")}, {"w": 0.1, "h": 0.1}])
@pytest.mark.asyncio
async def test_a_crop_outside_the_picture_or_too_small_is_refused(app, crop):
    async with client(app, OWNER) as http:
        response = await upload(http, jpeg(), **crop)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "avatar.invalid_crop"


@pytest.mark.asyncio
async def test_a_form_without_the_file_or_the_crop_is_refused(app):
    async with client(app, OWNER) as http:
        path = f"/api/workspaces/{HOME}/avatar"
        no_file = await http.put(path, data=form(), files={"x": ("a", b"b")})
        no_crop = await http.put(path, files={"file": ("a.jpg", jpeg())})
    for response in (no_file, no_crop):
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "avatar.malformed"


@pytest.mark.asyncio
async def test_an_upload_over_the_cap_is_refused_before_it_is_read(app):
    async with client(app, OWNER) as http:
        response = await upload(http, b"\xff" * (AVATAR_MAX_UPLOAD_BYTES + 1))
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_a_new_picture_retires_the_old_url_and_remove_retires_both(app):
    async with client(app, OWNER) as http:
        first = (await upload(http, jpeg())).json()["avatar"]
        second = (await upload(http, jpeg(colour=(200, 160, 0)))).json()["avatar"]
        assert first != second
        assert (await http.get(first)).status_code == 404
        assert (await http.get(second)).status_code == 200
        assert await listed_avatar(http) == second
        assert (await http.delete(f"/api/workspaces/{HOME}/avatar")).status_code == 204
        assert (await http.get(second)).status_code == 404
        assert await listed_avatar(http) is None
        assert (await http.delete(f"/api/workspaces/{HOME}/avatar")).status_code == 204


@pytest.mark.asyncio
async def test_the_workspace_payloads_carry_each_workspaces_url(app):
    async with client(app, EDITOR) as http:
        home = (await upload(http, jpeg())).json()["avatar"]
        me = (await http.get("/api/auth/me")).json()
        listed = (await http.get("/api/workspaces")).json()
    by_id = {row["id"]: row["avatar"] for row in me["workspaces"]}
    assert by_id == {str(HOME): home, str(OTHER): None}
    assert {row["id"]: row["avatar"] for row in listed["workspaces"]} == by_id
    async with app.state.sessions() as db:
        assert await workspace_avatar_urls(db, WorkspaceAvatar, [HOME, OTHER, HOME]) == {HOME: home}


@pytest.mark.asyncio
async def test_the_picture_goes_with_the_workspace(app):
    async with client(app, OWNER) as http:
        await upload(http, jpeg())
    async with app.state.sessions() as db:
        await db.execute(delete(Membership).where(Membership.workspace_id == HOME))
        await db.delete(await db.get(Workspace, HOME))
        await db.commit()
        assert await db.get(WorkspaceAvatar, HOME) is None


@pytest.mark.asyncio
async def test_the_openapi_document_names_the_refusals(app):
    async with client(app, OWNER) as http:
        document = (await http.get("/openapi.json")).json()
    put = document["paths"]["/api/workspaces/{workspace_id}/avatar"]["put"]["responses"]
    assert {"403", "404", "422", "429"} <= set(put)
    served = document["paths"]["/api/workspaces/{workspace_id}/avatar/{version}"]["get"]["responses"]
    assert "404" in served
    listed = document["components"]["schemas"]["WorkspaceOut"]["properties"]
    assert "avatar" in listed


def test_without_an_avatar_model_the_workspace_rows_are_unchanged():
    from inator_backend_kit.workspaces import workspace_out

    row = workspace_out(SimpleNamespace(id=HOME, name="Home", kind="shared"), SimpleNamespace(role="owner"))
    assert row == {"id": str(HOME), "name": "Home", "kind": "shared", "role": "owner"}


@pytest.mark.asyncio
async def test_a_member_demoted_while_the_picture_is_made_cannot_write_it(app, monkeypatch):
    import anyio.from_thread

    from inator_backend_kit import workspace_avatars

    make = workspace_avatars.make_avatar

    async def demote():
        async with app.state.sessions() as db:
            membership = await db.get(Membership, (HOME, EDITOR))
            membership.role = "viewer"
            await db.commit()

    def made_while_demoted(data, crop):
        anyio.from_thread.run(demote)
        return make(data, crop)

    monkeypatch.setattr(workspace_avatars, "make_avatar", made_while_demoted)
    async with client(app, EDITOR) as http:
        response = await upload(http, jpeg())
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "workspace_read_only"
        assert await listed_avatar(http) is None


@pytest.mark.asyncio
async def test_a_role_the_kit_does_not_know_is_refused_as_the_workspace_dependency_refuses_it(app):
    async with app.state.sessions() as db:
        membership = await db.get(Membership, (HOME, EDITOR))
        membership.role = "admin"
        await db.commit()
    async with client(app, EDITOR) as http:
        changed = await upload(http, jpeg())
        removed = await http.delete(f"/api/workspaces/{HOME}/avatar")
    for refused in (changed, removed):
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "workspace_role_invalid"
