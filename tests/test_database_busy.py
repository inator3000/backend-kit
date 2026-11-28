"""A statement that gave up waiting is "busy, retry", not a 500.

A write queued behind another transaction's lock past ``statement_timeout``
raises SQLSTATE 57014 (55P03 for ``lock_timeout`` or ``NOWAIT``); a deadlock's
victim gets 40P01 and a serialization failure 40001. Unhandled,
that was Starlette's plain-text 500 and a traceback, so a client could not
tell a passing lock wait from a broken server (healthinator3000, 2026-10-14).
The PostgreSQL proof is ``test_database_busy_postgres.py``; these tests raise
the driver error directly.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, FastAPI
import httpx
import pytest
from sqlalchemy.exc import DBAPIError

from inator_backend_kit import (
    DATABASE_BUSY_RESPONSE,
    declare_dependency_error_responses,
    setup_inator_app,
)
from inator_backend_kit.wiring import AuthBundle


class _DriverError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"driver error {sqlstate}")
        self.sqlstate = sqlstate


async def _get_db():
    yield None


async def _bounded_db():
    yield None


def _app(get_db=_get_db, **options) -> FastAPI:
    empty = APIRouter()
    app = FastAPI()

    @app.post("/api/items/{sqlstate}")
    async def write(sqlstate: str, db: None = Depends(get_db)) -> dict[str, bool]:
        if sqlstate != "ok":
            raise DBAPIError("UPDATE items SET name = $1", ("secret-param",), _DriverError(sqlstate))
        return {"ok": True}

    setup_inator_app(
        app,
        auth=AuthBundle(empty, empty, empty),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
        **options,
    )
    return app


async def _post(app: FastAPI, sqlstate: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="https://app.test",
    ) as client:
        return await client.post(f"/api/items/{sqlstate}")


@pytest.mark.asyncio
@pytest.mark.parametrize("sqlstate", ["57014", "55P03", "40P01", "40001"])
async def test_a_statement_that_gave_up_waiting_answers_503_with_retry_after(
    sqlstate: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        answer = await _post(_app(), sqlstate)

    assert answer.status_code == 503, answer.text
    assert answer.headers["Retry-After"] == "5"
    assert answer.json()["detail"]["code"] == "database_busy"
    assert "secret-param" not in answer.text
    assert "UPDATE items" not in answer.text
    assert "secret-param" not in caplog.text
    assert "/api/items/" in caplog.text
    assert f"SQLSTATE {sqlstate}" in caplog.text


@pytest.mark.asyncio
async def test_the_retry_delay_is_the_applications_choice() -> None:
    answer = await _post(_app(database_busy_retry_after_seconds=30), "57014")
    assert answer.status_code == 503
    assert answer.headers["Retry-After"] == "30"


@pytest.mark.asyncio
@pytest.mark.parametrize("options", [{}, {"database_busy_retry_after_seconds": None}])
async def test_any_other_database_error_stays_a_500(options: dict) -> None:
    app = _app(**options)
    answer = await _post(app, "42P01")  # undefined_table: a bug, not a wait
    assert answer.status_code == 500
    assert "secret-param" not in answer.text
    assert (await _post(app, "ok")).json() == {"ok": True}


@pytest.mark.asyncio
async def test_without_the_handler_a_busy_database_is_still_a_500() -> None:
    answer = await _post(_app(database_busy_retry_after_seconds=None), "57014")
    assert answer.status_code == 500


@pytest.mark.parametrize("value", [0, -1, 1.5, True, "5"])
def test_a_retry_delay_that_is_not_a_positive_whole_number_is_refused(value) -> None:
    with pytest.raises(ValueError, match="retry_after_seconds"):
        _app(database_busy_retry_after_seconds=value)


def test_an_application_with_a_statement_bound_lists_the_503_on_its_routes() -> None:
    declare_dependency_error_responses(_bounded_db, DATABASE_BUSY_RESPONSE)
    operation = _app(get_db=_bounded_db).openapi()["paths"]["/api/items/{sqlstate}"]["post"]
    assert "503" not in _app().openapi()["paths"]["/api/items/{sqlstate}"]["post"]["responses"]

    busy = operation["responses"]["503"]
    assert "Retry-After" in busy["headers"]
    detail = busy["content"]["application/json"]["schema"]["properties"]["detail"]
    assert detail["properties"]["code"]["enum"] == ["database_busy"]
