from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
import logging
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from inator_backend_kit.errors import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    InsufficientStorageError,
    NotFoundError,
    ServiceError,
)
from inator_backend_kit.http_errors import (
    DEFAULT_HTTP_STATUS_BY_ERROR_KIND,
    ApplicationErrorHttpSpec,
    application_error_http_spec,
    install_application_error_handler,
    install_service_error_handler,
    make_application_error_handler,
    render_application_error_message,
)


async def _request(app: FastAPI, path: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        return await client.get(path)


@pytest.mark.asyncio
async def test_explicit_catalog_renders_canonical_and_overridden_contracts() -> None:
    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            "note.conflict": application_error_http_spec(ErrorKind.CONFLICT),
            "note.missing": application_error_http_spec(
                ErrorKind.NOT_FOUND,
                status_code=410,
                detail_renderer=render_application_error_message,
                headers_renderer=lambda _error: {"X-Resource-State": "gone"},
            ),
        },
    )

    @app.get("/conflict")
    async def conflict() -> None:
        raise ConflictError(
            "note.conflict",
            "Conflict",
            params={"field": "title"},
        )

    @app.get("/missing")
    async def missing() -> None:
        raise NotFoundError("note.missing", "Gone")

    conflict_response = await _request(app, "/conflict")
    missing_response = await _request(app, "/missing")

    assert conflict_response.status_code == 409
    assert conflict_response.json() == {
        "detail": {
            "code": "note.conflict",
            "message": "Conflict",
            "params": {"field": "title"},
        }
    }
    assert missing_response.status_code == 410
    assert missing_response.json() == {"detail": "Gone"}
    assert missing_response.headers["x-resource-state"] == "gone"


@pytest.mark.asyncio
async def test_insufficient_storage_renders_as_507_with_the_canonical_envelope() -> None:
    """A write refused for lack of disk space is a 507, not a 503 or 500.

    503 would tell a client the whole service is down; the read paths still
    work. 507 (Insufficient Storage) is the status that says exactly this.
    """

    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            "insufficient_storage": application_error_http_spec(
                ErrorKind.INSUFFICIENT_STORAGE
            ),
        },
    )

    @app.get("/write")
    async def write() -> None:
        raise InsufficientStorageError(
            "insufficient_storage",
            "Not enough free disk space to store this write",
        )

    response = await _request(app, "/write")

    assert response.status_code == 507
    assert response.json() == {
        "detail": {
            "code": "insufficient_storage",
            "message": "Not enough free disk space to store this write",
        }
    }


@pytest.mark.asyncio
async def test_application_error_details_encode_uuid_and_datetime_values() -> None:
    resource_id = UUID("019f4e5a-e7e4-7624-a526-bc64eea900db")
    changed_at = datetime(2026, 8, 26, 0, 15, 30, tzinfo=UTC)
    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            "note.conflict": application_error_http_spec(
                ErrorKind.CONFLICT,
                detail_renderer=lambda _error: {
                    "message": "Still referenced",
                    "resource_id": resource_id,
                    "changed_at": changed_at,
                },
            ),
        },
    )

    @app.get("/conflict")
    async def conflict() -> None:
        raise ConflictError("note.conflict", "Conflict")

    response = await _request(app, "/conflict")

    assert response.status_code == 409
    assert response.json() == {
        "detail": {
            "message": "Still referenced",
            "resource_id": str(resource_id),
            "changed_at": "2026-08-26T00:15:30+00:00",
        }
    }


@pytest.mark.asyncio
async def test_unknown_internal_and_renderer_failures_are_fail_closed() -> None:
    def broken_renderer(_error: ApplicationError) -> Any:
        raise RuntimeError("secret renderer failure")

    def unserializable_renderer(_error: ApplicationError) -> object:
        return object()

    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            "known.broken": application_error_http_spec(
                ErrorKind.CONFLICT,
                detail_renderer=broken_renderer,
            ),
            "known.unserializable": application_error_http_spec(
                ErrorKind.CONFLICT,
                detail_renderer=unserializable_renderer,
            ),
            "internal.probe": application_error_http_spec(ErrorKind.INTERNAL),
            "known.kind_mismatch": application_error_http_spec(ErrorKind.NOT_FOUND),
        },
    )

    @app.get("/unknown")
    async def unknown() -> None:
        raise ConflictError("unknown.secret", "do not expose this")

    @app.get("/internal")
    async def internal() -> None:
        raise ApplicationError("internal.probe", "also secret")

    @app.get("/broken")
    async def broken() -> None:
        raise ConflictError("known.broken", "renderer receives this")

    @app.get("/unserializable")
    async def unserializable() -> None:
        raise ConflictError("known.unserializable", "do not expose this")

    @app.get("/kind-mismatch")
    async def kind_mismatch() -> None:
        raise ConflictError("known.kind_mismatch", "wrong semantic kind")

    for path in (
        "/unknown",
        "/internal",
        "/broken",
        "/unserializable",
        "/kind-mismatch",
    ):
        response = await _request(app, path)
        assert response.status_code == 500
        assert response.json() == {"detail": "Internal server error"}


@pytest.mark.asyncio
async def test_unserializable_application_error_is_logged_and_fails_closed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    install_application_error_handler(
        app,
        catalog={
            "known.unserializable": application_error_http_spec(
                ErrorKind.CONFLICT,
                detail_renderer=lambda _error: object(),
            ),
        },
    )

    @app.get("/unserializable")
    async def unserializable() -> None:
        raise ConflictError("known.unserializable", "do not expose this")

    with caplog.at_level(logging.ERROR, logger="inator_backend_kit.http_errors"):
        response = await _request(app, "/unserializable")

    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}
    assert "known.unserializable" in caplog.text
    assert "status=409" in caplog.text


@pytest.mark.asyncio
async def test_unserializable_unknown_detail_uses_fixed_last_resort_response() -> None:
    app = FastAPI()
    install_application_error_handler(app, catalog={}, unknown_detail=object())

    @app.get("/unknown")
    async def unknown() -> None:
        raise ConflictError("unknown.secret", "do not expose this")

    response = await _request(app, "/unknown")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error"}


def test_handler_copies_and_validates_catalog_at_construction() -> None:
    catalog: dict[str, ApplicationErrorHttpSpec] = {
        "probe.conflict": application_error_http_spec(ErrorKind.CONFLICT)
    }
    handler = make_application_error_handler(catalog=catalog)
    catalog.clear()
    assert callable(handler)

    with pytest.raises(ValueError):
        ApplicationErrorHttpSpec(kind=ErrorKind.CONFLICT, status_code=399)
    with pytest.raises(TypeError):
        make_application_error_handler(catalog={"probe.conflict": object()})  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        DEFAULT_HTTP_STATUS_BY_ERROR_KIND[ErrorKind.CONFLICT] = 418  # type: ignore[index]


@pytest.mark.asyncio
async def test_service_error_adapter_preserves_existing_wire_shape_and_headers() -> (
    None
):
    class MoneyServiceError(Exception):
        def __init__(
            self,
            *,
            status_code: int,
            detail: Any,
            headers: Mapping[str, str] | None = None,
        ) -> None:
            self.status_code = status_code
            self.detail = detail
            self.headers = headers

    app = FastAPI()
    install_service_error_handler(app)
    install_service_error_handler(app, error_type=MoneyServiceError)

    @app.get("/kit")
    async def kit_error() -> None:
        raise ServiceError(
            503, {"code": "dependency_unavailable"}, {"Retry-After": "5"}
        )

    @app.get("/app")
    async def app_error() -> None:
        raise MoneyServiceError(status_code=422, detail="legacy detail")

    kit_response = await _request(app, "/kit")
    app_response = await _request(app, "/app")

    assert kit_response.status_code == 503
    assert kit_response.json() == {"detail": {"code": "dependency_unavailable"}}
    assert kit_response.headers["retry-after"] == "5"
    assert app_response.status_code == 422
    assert app_response.json() == {"detail": "legacy detail"}
