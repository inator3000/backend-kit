"""Account avatars: what an upload becomes, who is served it, and what is
refused. Each test goes through the routes, as a browser would."""

from __future__ import annotations

from io import BytesIO
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI, Header, HTTPException
from PIL import Image
from sqlalchemy import String
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.avatars import (
    AVATAR_EDGE,
    AVATAR_MAX_UPLOAD_BYTES,
    AvatarRouterConfig,
    UUIDv7UserAvatarMixin,
    avatar_me_extra,
    avatar_urls,
    create_avatar_router,
)
from inator_backend_kit.dependency_error_responses import install_dependency_error_responses
from inator_backend_kit.models import UUIDv7PrimaryKeyMixin
from inator_backend_kit.request_body_limits import install_request_body_limits
from inator_backend_kit.testing import asgi_client, sqlite_test_engine

ALICE = UUID("01900000-0000-7000-8000-000000000001")
BOB = UUID("01900000-0000-7000-8000-000000000002")
CAROL = UUID("01900000-0000-7000-8000-000000000003")
GPS_IFD = 0x8825


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))


class UserAvatar(UUIDv7UserAvatarMixin, Base):
    __tablename__ = "user_avatars"


def jpeg(width: int = 300, height: int = 200, *, gps: bool = False) -> bytes:
    image = Image.new("RGB", (width, height), (200, 40, 40))
    exif = Image.Exif()
    if gps:
        exif[0x010F] = "PhoneMaker"
        exif.get_ifd(GPS_IFD).update({1: "N", 2: (50.0, 27.0, 0.0)})
    out = BytesIO()
    image.save(out, "JPEG", exif=exif.tobytes())
    return out.getvalue()


def bands() -> bytes:
    """200 x 100: red, then green across the middle 100, then blue."""

    image = Image.new("RGB", (200, 100), (0, 200, 0))
    image.paste((220, 0, 0), (0, 0, 50, 100))
    image.paste((0, 0, 220), (150, 0, 200, 100))
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def form(x=0.0, y=0.0, w=1.0, h=1.0) -> dict[str, str]:
    return {"crop_x": str(x), "crop_y": str(y), "crop_w": str(w), "crop_h": str(h)}


@pytest_asyncio.fixture
async def app(tmp_path):
    engine = sqlite_test_engine(tmp_path / "avatars.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add_all([User(id=ALICE, username="alice"), User(id=BOB, username="bob"),
                    User(id=CAROL, username="carol")])
        await db.commit()

    async def get_db():
        async with sessions() as db:
            yield db

    async def current_user(x_user: str | None = Header(default=None), db=Depends(get_db)):
        user = await db.get(User, UUID(x_user)) if x_user else None
        if user is None:
            raise HTTPException(401, "Not signed in")
        return user

    # Alice and Bob share a workspace; Carol shares none with them.
    async def can_view(db: AsyncSession, viewer, owner_id) -> bool:
        return {viewer.id, owner_id} <= {ALICE, BOB}

    me_extra = avatar_me_extra(UserAvatar)
    application = FastAPI()
    install_request_body_limits(application)
    application.include_router(
        create_avatar_router(AvatarRouterConfig(
            model=UserAvatar, get_db=get_db, get_current_user=current_user, can_view=can_view,
        )),
        prefix="/api",
    )

    @application.get("/api/auth/me")
    async def me(user=Depends(current_user), db=Depends(get_db)):
        return {"id": str(user.id), **(await me_extra(user, db))}

    application.state.sessions = sessions
    yield application
    await engine.dispose()


def client(app, user: UUID | None):
    return asgi_client(app, headers={"X-User": str(user)} if user else None)


async def upload(http, data: bytes, **crop) -> object:
    return await http.put(
        "/api/auth/avatar", files={"file": ("me.jpg", data, "image/jpeg")}, data=form(**crop)
    )


@pytest.mark.asyncio
async def test_an_upload_is_served_as_a_square_webp_without_its_metadata(app):
    async with client(app, ALICE) as http:
        response = await upload(http, jpeg(gps=True), x=0.1, y=0.0, w=0.6, h=0.9)
        assert response.status_code == 200
        url = response.json()["avatar"]
        assert (await http.get("/api/auth/me")).json()["avatar"] == url
        served = await http.get(url)
    assert served.status_code == 200
    assert served.headers["content-type"] == "image/webp"
    assert "immutable" in served.headers["cache-control"]
    assert served.headers["x-content-type-options"] == "nosniff"
    picture = Image.open(BytesIO(served.content))
    assert picture.format == "WEBP"
    assert picture.size == (AVATAR_EDGE, AVATAR_EDGE)
    assert not picture.getexif()
    assert b"PhoneMaker" not in served.content and b"Exif" not in served.content


@pytest.mark.asyncio
async def test_a_rectangle_is_cut_square_around_its_centre_not_stretched(app):
    async with client(app, ALICE) as http:
        url = (await upload(http, bands())).json()["avatar"]
        served = await http.get(url)
    picture = Image.open(BytesIO(served.content)).convert("RGB")
    # The whole 200 x 100 picture was sent: its centred 100 x 100 is green
    # from edge to edge; stretched, the edges would be red and blue.
    for x in (4, AVATAR_EDGE // 2, AVATAR_EDGE - 5):
        red, green, blue = picture.getpixel((x, AVATAR_EDGE // 2))
        assert green > 150 and red < 60 and blue < 60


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
    async with client(app, ALICE) as http:
        response = await upload(http, data)
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "avatar.unsupported_type"
        assert (await http.get("/api/auth/me")).json()["avatar"] is None


@pytest.mark.parametrize(
    "crop",
    [
        {"x": 0.8, "w": 0.5},
        {"x": -0.2},
        {"w": 0.0},
        {"w": float("nan")},
        {"w": float("inf")},
        # 300 x 200: a tenth of the height is 20 px, under the 32 px least.
        {"w": 0.1, "h": 0.1},
    ],
)
@pytest.mark.asyncio
async def test_a_crop_outside_the_picture_or_too_small_is_refused(app, crop):
    async with client(app, ALICE) as http:
        response = await upload(http, jpeg(), **crop)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "avatar.invalid_crop"


@pytest.mark.asyncio
async def test_a_form_without_the_file_or_the_crop_is_refused(app):
    async with client(app, ALICE) as http:
        no_file = await http.put("/api/auth/avatar", data=form(), files={"x": ("a", b"b")})
        no_crop = await http.put("/api/auth/avatar", files={"file": ("a.jpg", jpeg())})
        not_a_form = await http.put("/api/auth/avatar", json={"file": "a"})
    for response in (no_file, no_crop, not_a_form):
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "avatar.malformed"


@pytest.mark.asyncio
async def test_an_upload_over_the_cap_is_refused_before_it_is_read(app):
    async with client(app, ALICE) as http:
        response = await upload(http, b"\xff" * (AVATAR_MAX_UPLOAD_BYTES + 1))
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_a_new_picture_retires_the_old_url_and_remove_retires_both(app):
    async with client(app, ALICE) as http:
        first = (await upload(http, jpeg())).json()["avatar"]
        second = (await upload(http, bands())).json()["avatar"]
        assert first != second
        assert (await http.get(first)).status_code == 404
        assert (await http.get(second)).status_code == 200
        assert (await http.delete("/api/auth/avatar")).status_code == 204
        assert (await http.get(second)).status_code == 404
        assert (await http.get("/api/auth/me")).json()["avatar"] is None
        assert (await http.delete("/api/auth/avatar")).status_code == 204


@pytest.mark.asyncio
async def test_who_may_see_a_picture_is_the_applications_word(app):
    async with client(app, ALICE) as http:
        url = (await upload(http, jpeg())).json()["avatar"]
    async with client(app, BOB) as http:
        assert (await http.get(url)).status_code == 200
    async with client(app, CAROL) as http:
        refused = await http.get(url)
    assert refused.status_code == 404
    assert refused.json()["detail"]["code"] == "avatar.not_found"
    async with client(app, None) as http:
        assert (await http.get(url)).status_code == 401
        assert (await upload(http, jpeg())).status_code == 401


@pytest.mark.asyncio
# An application whose tests turn SQLAlchemy's deprecations into errors
# (healthinator3000) lists its members' and workspaces' pictures too.
@pytest.mark.filterwarnings("error::sqlalchemy.exc.SADeprecationWarning")
async def test_a_members_list_gets_every_url_without_loading_pictures(app):
    async with client(app, ALICE) as http:
        alice = (await upload(http, jpeg())).json()["avatar"]
    async with client(app, CAROL) as http:
        assert (await upload(http, jpeg())).status_code == 200
    async with app.state.sessions() as db:
        urls = await avatar_urls(db, UserAvatar, [ALICE, BOB, ALICE])
    assert urls == {ALICE: alice}


@pytest.mark.asyncio
async def test_the_picture_goes_with_the_account(app):
    async with client(app, ALICE) as http:
        await upload(http, jpeg())
    async with app.state.sessions() as db:
        await db.delete(await db.get(User, ALICE))
        await db.commit()
        assert await db.get(UserAvatar, ALICE) is None


@pytest.mark.asyncio
async def test_the_openapi_document_names_the_upload_rate_limit(app):
    install_dependency_error_responses(app)
    async with client(app, ALICE) as http:
        document = (await http.get("/openapi.json")).json()
    put = document["paths"]["/api/auth/avatar"]["put"]["responses"]
    assert "429" in put
    assert "Retry-After" in put["429"].get("headers", {})


@pytest.mark.asyncio
async def test_a_conditional_put_never_replaces_a_picture_it_did_not_expect(tmp_path):
    # SQLAvatars.put(only_while=...): the provider's picture replaces only the
    # avatar seen before its fetch, so an upload made meanwhile is kept.
    from inator_backend_kit.avatars import SQLAvatars

    engine = sqlite_test_engine(tmp_path / "put.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            db.add(User(id=ALICE, username="alice"))
            await db.commit()
            avatars = SQLAvatars(db, UserAvatar)
            assert await avatars.put(ALICE, b"first", "a" * 64, only_while=None) is True
            # Only while absent: there is one now.
            assert await avatars.put(ALICE, b"second", "b" * 64, only_while=None) is False
            # Only over a picture it no longer has.
            assert await avatars.put(ALICE, b"third", "c" * 64, only_while="z" * 64) is False
            assert (await avatars.picture(ALICE)).image == b"first"
            assert await avatars.put(ALICE, b"fourth", "d" * 64, only_while="a" * 64) is True
            assert await avatars.put(ALICE, b"upload", "e" * 64) is True
            assert (await avatars.picture(ALICE)).sha256 == "e" * 64
    finally:
        await engine.dispose()
