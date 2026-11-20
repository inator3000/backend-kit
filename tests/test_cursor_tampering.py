"""A tampered unsigned cursor is a 400, not a 500 from the database driver.

An unsigned cursor is base64 JSON anyone can edit. A value of the right
type that no database binds reached the driver: an int past int64 (or past
an ``Integer`` column's int32), text with NUL or a lone surrogate, a
datetime that overflows when converted to UTC. On PostgreSQL every one of
them was an unhandled ``DBAPIError``; on SQLite the int64 overflow and the
surrogate were. ``test_cursor_tampering_postgres.py`` runs the same cases on
PostgreSQL.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import httpx
import pytest
import sqlalchemy as sa
from fastapi import Depends, FastAPI
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.database import create_async_session_bundle
from inator_backend_kit.http_errors import cursor_error_handler
from inator_backend_kit.pagination import (
    CursorCodec,
    CursorError,
    CursorShapeMismatch,
    apply_keyset,
)


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "cursor_tamper_items"
    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


BY_ID = CursorCodec(namespace="items", sort="id", key_types=(int,))
BY_NAME = CursorCodec(namespace="items", sort="name", key_types=(str, int))
BY_TIME = CursorCodec(namespace="items", sort="created", key_types=(datetime, int))


def int32_codec() -> CursorCodec:
    """For an int key compared with an ``Integer`` (int4) column."""

    return CursorCodec(namespace="items", sort="id", key_types=(int,), int_bits=32)


def forge(payload: object) -> str:
    raw = (
        payload
        if isinstance(payload, bytes)
        else json.dumps(payload, separators=(",", ":")).encode()
    )
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


TAMPERED = {
    "int beyond int64": (
        "/by-id",
        forge({"v": 1, "n": "items", "s": "id", "k": [["int", str(2**70)]]}),
    ),
    "text with NUL": (
        "/by-name",
        forge({"v": 1, "n": "items", "s": "name", "k": [["str", "a\u0000b"], ["int", "1"]]}),
    ),
    "text with a lone surrogate": (
        "/by-name",
        forge(b'{"v":1,"n":"items","s":"name","k":[["str","a\\ud800b"],["int","1"]]}'),
    ),
    "datetime of year 1 east of UTC": (
        "/by-time",
        forge(
            {
                "v": 1,
                "n": "items",
                "s": "created",
                "k": [["datetime", "0001-01-01T00:00:00+14:00"], ["int", "1"]],
            }
        ),
    ),
    "datetime of year 9999 west of UTC": (
        "/by-time",
        forge(
            {
                "v": 1,
                "n": "items",
                "s": "created",
                "k": [["datetime", "9999-12-31T23:59:59-12:00"], ["int", "1"]],
            }
        ),
    ),
}


BEYOND_INT32 = forge({"v": 1, "n": "items", "s": "id", "k": [["int", str(2**40)]]})


def deploy(url: str, *, id_codec: CursorCodec = BY_ID) -> tuple[FastAPI, object]:
    bundle = create_async_session_bundle(url)

    async def get_db():
        async with bundle.session_factory() as session:
            yield session

    app = FastAPI()
    app.add_exception_handler(CursorError, cursor_error_handler)

    async def page(db, codec: CursorCodec, columns, cursor: str | None) -> dict:
        values = codec.decode(cursor) if cursor else None
        query = apply_keyset(sa.select(Item), columns=columns, page_size=2, values=values)
        rows = (await db.execute(query)).scalars().all()
        return {"ids": [row.id for row in rows]}

    @app.get("/by-id")
    async def by_id(cursor: str | None = None, db=Depends(get_db)) -> dict:
        return await page(db, id_codec, [Item.id], cursor)

    @app.get("/by-name")
    async def by_name(cursor: str | None = None, db=Depends(get_db)) -> dict:
        return await page(db, BY_NAME, [Item.name, Item.id], cursor)

    @app.get("/by-time")
    async def by_time(cursor: str | None = None, db=Depends(get_db)) -> dict:
        return await page(db, BY_TIME, [Item.created_at, Item.id], cursor)

    return app, bundle


async def _seeded(url: str, *, id_codec: CursorCodec = BY_ID):
    app, bundle = deploy(url, id_codec=id_codec)
    try:
        async with bundle.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sa.insert(Item),
                [
                    {"id": i, "name": f"n{i}", "created_at": datetime(2026, 1, 1, tzinfo=UTC)}
                    for i in range(1, 6)
                ],
            )
    except BaseException:
        await bundle.dispose()
        raise
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://t"), bundle


async def assert_tampered_cursors_answer_400(url: str) -> None:
    client, bundle = await _seeded(url)
    try:
        async with client:
            valid = await client.get("/by-id", params={"cursor": BY_ID.encode(3)})
            assert (valid.status_code, valid.json()) == (200, {"ids": [2, 1]})
            answers = {}
            for name, (path, cursor) in TAMPERED.items():
                answer = await client.get(path, params={"cursor": cursor})
                answers[name] = answer.status_code
        assert answers == dict.fromkeys(TAMPERED, 400)
    finally:
        await bundle.dispose()


async def assert_an_int32_codec_refuses_what_an_integer_column_cannot_bind(url: str) -> None:
    client, bundle = await _seeded(url, id_codec=int32_codec())
    try:
        async with client:
            answer = await client.get("/by-id", params={"cursor": BEYOND_INT32})
        assert answer.status_code == 400, answer.text
    finally:
        await bundle.dispose()


@pytest.mark.asyncio
async def test_tampered_cursors_answer_400_on_sqlite(tmp_path) -> None:
    await assert_tampered_cursors_answer_400(f"sqlite+aiosqlite:///{tmp_path / 'c.db'}")


@pytest.mark.parametrize("name", sorted(TAMPERED))
def test_decode_refuses_what_no_database_binds(name: str) -> None:
    path, cursor = TAMPERED[name]
    codec = {"/by-id": BY_ID, "/by-name": BY_NAME, "/by-time": BY_TIME}[path]
    with pytest.raises(CursorShapeMismatch):
        codec.decode(cursor)


def test_a_64_bit_codec_takes_what_an_int64_column_binds() -> None:
    codec = CursorCodec(namespace="items", sort="id", key_types=(int,))
    assert codec.decode(codec.encode(2**40)) == (2**40,)
    assert codec.decode(codec.encode(2**63 - 1)) == (2**63 - 1,)
    with pytest.raises(CursorShapeMismatch):
        codec.decode(forge({"v": 1, "n": "items", "s": "id", "k": [["int", str(2**63)]]}))


def test_an_int32_codec_refuses_an_int_past_int32() -> None:
    with pytest.raises(CursorShapeMismatch):
        int32_codec().decode(BEYOND_INT32)
    assert int32_codec().decode(int32_codec().encode(2**31 - 1)) == (2**31 - 1,)


def test_a_numeric_key_past_int64_pages_when_the_codec_is_unbounded() -> None:
    # A total in cents compared with a Numeric expression passes int64; the
    # codec's own next cursor must decode. The default codec refuses to mint
    # one its decode would answer 400, and names the option.
    codec = CursorCodec(namespace="items", sort="total", key_types=(int,), int_bits=None)
    for total in (2**63, 10**21, -(10**21)):
        assert codec.decode(codec.encode(total)) == (total,)
    for bits, total in ((64, 2**63), (64, -(2**63) - 1), (32, 2**31)):
        default = CursorCodec(namespace="items", sort="total", key_types=(int,), int_bits=bits)
        with pytest.raises(ValueError, match="int_bits=None"):
            default.encode(total)
        assert default.decode(default.encode(total - 1 if total > 0 else total + 1))
