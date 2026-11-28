"""Fresh-environment smoke for the ``photos`` extra's upload routes.

Run it with an interpreter whose environment holds only
``inator-backend-kit[photos]`` and ``aiosqlite`` (the database driver the
smoke's own SQLite needs; it brings no form parser)::

    uv venv smoke && uv pip install --python smoke/bin/python \
        "dist/inator_backend_kit-<v>-py3-none-any.whl[photos]" aiosqlite
    smoke/bin/python -I scripts/smoke_photos_extra.py

It mounts the account avatar router, signs a user in through a header and
uploads a picture as a browser does (``multipart/form-data`` PUT). The kit's
test extra installs a form parser for its own suite, so only a fresh
environment shows whether the extra an application installs brings one:
without it Starlette's form parsing asserts and the upload answers 500.
Exits non-zero unless the upload is stored and served back.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException
from PIL import Image
from sqlalchemy import String
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.avatars import (
    AvatarRouterConfig,
    UUIDv7UserAvatarMixin,
    create_avatar_router,
)
from inator_backend_kit.models import UUIDv7PrimaryKeyMixin
from inator_backend_kit.request_body_limits import install_request_body_limits

ALICE = UUID("01900000-0000-7000-8000-000000000001")
BOUNDARY = "photos-extra-smoke"


class Base(DeclarativeBase):
    pass


class User(UUIDv7PrimaryKeyMixin, Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(64))


class UserAvatar(UUIDv7UserAvatarMixin, Base):
    __tablename__ = "user_avatars"


def multipart_picture() -> bytes:
    picture = BytesIO()
    Image.new("RGB", (64, 48), (200, 40, 40)).save(picture, "PNG")
    fields = {"crop_x": "0", "crop_y": "0", "crop_w": "1", "crop_h": "1"}
    body = b"".join(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    )
    body += (
        (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="file"; filename="me.png"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + picture.getvalue()
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    return body


async def call(
    app: FastAPI,
    method: str,
    path: str,
    body: bytes = b"",
    content_type: str | None = None,
) -> tuple[int, dict[str, str], bytes]:
    headers = [(b"host", b"smoke.test"), (b"x-user", str(ALICE).encode())]
    if content_type is not None:
        headers += [
            (b"content-type", content_type.encode()),
            (b"content-length", str(len(body)).encode()),
        ]
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("smoke.test", 80),
        "root_path": "",
    }
    try:
        await app(scope, receive, send)
    except Exception as error:  # an unhandled error is the 500 a server would answer
        return 500, {}, repr(error).encode()
    start = next(m for m in sent if m["type"] == "http.response.start")
    answer = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return (
        start["status"],
        {k.decode(): v.decode() for k, v in start["headers"]},
        answer,
    )


async def main() -> int:
    with tempfile.TemporaryDirectory() as scratch:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{Path(scratch) / 'smoke.db'}"
        )
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add(User(id=ALICE, username="alice"))
            await db.commit()

        async def get_db():
            async with sessions() as db:
                yield db

        async def current_user(
            x_user: str | None = Header(default=None), db=Depends(get_db)
        ):
            user = await db.get(User, UUID(x_user)) if x_user else None
            if user is None:
                raise HTTPException(401, "Not signed in")
            return user

        app = FastAPI()
        install_request_body_limits(app)
        app.include_router(
            create_avatar_router(
                AvatarRouterConfig(
                    model=UserAvatar,
                    get_db=get_db,
                    get_current_user=current_user,
                )
            ),
            prefix="/api",
        )
        try:
            status, _, answer = await call(
                app,
                "PUT",
                "/api/auth/avatar",
                multipart_picture(),
                f"multipart/form-data; boundary={BOUNDARY}",
            )
            if status != 200:
                print(
                    f"photos extra: avatar upload answered {status}: {answer[:200]!r}"
                )
                return 1
            url = json.loads(answer)["avatar"]
            status, headers, picture = await call(app, "GET", url)
            if (
                status != 200
                or headers.get("content-type") != "image/webp"
                or not picture
            ):
                print(
                    f"photos extra: stored avatar answered {status} {headers.get('content-type')}"
                )
                return 1
        finally:
            await engine.dispose()
    print("photos extra: avatar upload stored and served")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
