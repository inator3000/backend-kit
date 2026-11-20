"""A kit request type on ``x: T = Query()`` fails the app, not the request.

FastAPI drops ``Annotated`` metadata when the FastAPI marker is the default,
so ``q: Name128 = Query()`` had no length cap and took NUL, and ``day:
BoundedDate = Query()`` reached day arithmetic unvalidated: 500s on
PostgreSQL that look right in review and pass on SQLite. The app now refuses
to start with such a parameter; the working spellings still start.
"""

from __future__ import annotations

from typing import Annotated

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, Header, Query
from pydantic import Field

from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.datetimes import BoundedDate, IanaTimezoneName
from inator_backend_kit.validation import Name128, bounded_string
from inator_backend_kit.wiring import AuthBundle


async def _get_db():
    yield None


async def _no_bootstrap(_db, _log_prefix) -> None:
    return None


def _setup(app: FastAPI) -> FastAPI:
    router = APIRouter()
    setup_inator_app(
        app,
        auth=AuthBundle(router, router, router, bootstrap_check=_no_bootstrap),
        get_db=_get_db,
        invite_model=object,
        log_prefix="[probe]",
        static_dir="/nonexistent",
    )
    return app


def _dropping_routes() -> dict[str, FastAPI]:
    apps: dict[str, FastAPI] = {}

    day = FastAPI()

    @day.get("/day")
    async def by_day(day: BoundedDate = Query()) -> dict:
        return {}

    apps["BoundedDate = Query()"] = day

    zone = FastAPI()

    @zone.get("/zone")
    async def by_zone(tz: IanaTimezoneName = Query(default="UTC")) -> dict:
        return {}

    apps["IanaTimezoneName = Query()"] = zone

    name = FastAPI()

    @name.get("/search")
    async def search(q: Name128 = Query(description="search")) -> dict:
        return {}

    apps["Name128 = Query()"] = name

    header = FastAPI()

    @header.get("/label")
    async def label(
        x_label: Annotated[str, bounded_string(max_length=8)] = Header(),
    ) -> dict:
        return {}

    apps["bounded_string = Header()"] = header

    field = FastAPI()

    @field.get("/short")
    async def short(q: Annotated[str, Field(max_length=3)] = Query()) -> dict:
        return {}

    apps["Field(max_length=3) = Query()"] = field

    dependency = FastAPI()

    def search_text(q: Name128 = Query()) -> str:
        return q

    @dependency.get("/things")
    async def things(q: str = Depends(search_text)) -> dict:
        return {}

    apps["in a dependency"] = dependency
    return apps


@pytest.mark.parametrize("case", sorted(_dropping_routes()))
def test_setup_refuses_a_parameter_whose_validation_fastapi_drops(case: str) -> None:
    with pytest.raises(RuntimeError, match="drops the validation"):
        _setup(_dropping_routes()[case])


@pytest.mark.asyncio
async def test_a_route_added_after_setup_fails_the_start() -> None:
    app = _setup(FastAPI())

    @app.get("/late")
    async def late(day: BoundedDate = Query()) -> dict:
        return {}

    with pytest.raises(RuntimeError, match="/late: day"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.asyncio
async def test_the_spellings_that_keep_validation_start_and_validate() -> None:
    app = FastAPI()

    @app.get("/search")
    async def search(
        q: Annotated[Name128, Query(description="search")],
        day: BoundedDate | None = Query(default=None),
        tz: IanaTimezoneName = "UTC",
    ) -> dict:
        return {"q": q}

    _setup(app)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        assert (await client.get("/search", params={"q": "lamp"})).status_code == 200
        assert (await client.get("/search", params={"q": "a\x00b"})).status_code == 422
        assert (await client.get("/search", params={"q": "a" * 500})).status_code == 422
        too_early = {"q": "lamp", "day": "0001-01-01"}
        assert (await client.get("/search", params=too_early)).status_code == 422
