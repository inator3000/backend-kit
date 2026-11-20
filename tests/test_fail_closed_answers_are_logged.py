"""The kit's fail-closed 500 and 503 say why in the log.

They answer a bare ``Internal server error`` / ``{"ok": false}`` on purpose,
and a handled exception leaves no traceback, so without a log line the
access log's status was the only trace of what went wrong.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import APIRouter, FastAPI

from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.errors import ConflictError, ErrorKind
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)
from inator_backend_kit.testing import asgi_client
from inator_backend_kit.wiring import AuthBundle

SECRET = "s3cr3t-in-the-message"


async def _get_db():
    class Db:
        async def execute(self, *_args, **_kwargs):
            return None

    yield Db()


async def vanished_store(_db):
    raise OSError("store directory vanished: /data/files")


def _app() -> FastAPI:
    app = FastAPI()
    install_application_error_handler(
        app, catalog={"thing_missing": application_error_http_spec(ErrorKind.NOT_FOUND)}
    )

    @app.get("/api/uncatalogued")
    async def uncatalogued():
        raise ConflictError("thing_archived", f"archived {SECRET}", params={"k": SECRET})

    @app.get("/api/wrong-kind")
    async def wrong_kind():
        raise ConflictError("thing_missing", f"no such thing {SECRET}")

    router = APIRouter()
    setup_inator_app(
        app,
        auth=AuthBundle(router, router, router),
        get_db=_get_db,
        invite_model=object,
        log_prefix="[probe]",
        static_dir="/nonexistent",
        readiness_checks=(vanished_store,),
    )
    return app


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name.startswith("inator_backend_kit")
        and record.levelno >= logging.WARNING
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "words"),
    [
        ("/api/uncatalogued", ("thing_archived", "conflict", "not in the catalog")),
        ("/api/wrong-kind", ("thing_missing", "conflict", "not_found")),
    ],
)
async def test_an_application_error_answered_500_is_logged_by_code_and_kind(
    caplog: pytest.LogCaptureFixture, path: str, words: tuple[str, ...]
) -> None:
    caplog.set_level(logging.DEBUG)
    async with asgi_client(_app(), raise_app_exceptions=False) as http:
        answer = await http.get(path)

    assert answer.status_code == 500
    assert answer.json() == {"detail": "Internal server error"}
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    line = records[0].getMessage()
    assert all(word in line for word in words), line
    assert SECRET not in line


@pytest.mark.asyncio
async def test_a_readiness_check_that_raises_is_logged_with_its_cause(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with asgi_client(_app(), raise_app_exceptions=False) as http:
        answer = await http.get("/api/ready")

    assert answer.status_code == 503
    assert answer.json() == {"ok": False}
    records = _records(caplog)
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    assert "vanished_store" in records[0].getMessage()
    assert records[0].exc_info is not None
    assert "store directory vanished" in str(records[0].exc_info[1])
