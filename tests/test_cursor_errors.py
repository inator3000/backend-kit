"""A cursor ``CursorCodec.decode`` refuses is the client's error, not a 500.

``CursorError`` is a ``ValueError``; without a handler a tampered or stale
cursor became an Internal Server Error, so nine applications wrapped every
decode themselves, three different ways.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
import httpx
import pytest

from inator_backend_kit import CursorCodec, setup_inator_app
from inator_backend_kit.wiring import AuthBundle

ITEMS = CursorCodec(namespace="items", sort="id_desc", key_types=(int,))
OTHER = CursorCodec(namespace="other", sort="id_desc", key_types=(int,))


async def _no_db():
    if False:
        yield None


def _app() -> FastAPI:
    empty = APIRouter()
    app = FastAPI()

    @app.get("/api/items")
    async def items(cursor: str | None = None) -> dict[str, int]:
        after = ITEMS.decode(cursor)[0] if cursor else 0
        return {"after": after}

    setup_inator_app(
        app,
        auth=AuthBundle(empty, empty, empty),
        get_db=_no_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
    )
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cursor", "code"),
    [
        ("not-a-cursor", "invalid_cursor"),
        (ITEMS.encode(7)[:-3], "invalid_cursor"),
        (OTHER.encode(7), "cursor_namespace_mismatch"),
    ],
)
async def test_a_refused_cursor_answers_400_with_its_code(cursor: str, code: str) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app(), raise_app_exceptions=False),
        base_url="https://app.test",
    ) as client:
        answer = await client.get("/api/items", params={"cursor": cursor})
        good = await client.get("/api/items", params={"cursor": ITEMS.encode(7)})

    assert answer.status_code == 400, answer.text
    assert answer.json()["detail"]["code"] == code
    assert cursor not in answer.text
    assert good.json() == {"after": 7}
