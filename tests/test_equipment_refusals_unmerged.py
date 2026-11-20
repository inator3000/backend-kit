"""Equipment refusals answer their own status wherever the router is mounted.

An application that installs only its own catalog (it never heard of
``EQUIPMENT_ERROR_CATALOG``) used to answer every equipment refusal 500,
while its catalog-completeness test, which reads only the application's
source, stayed green.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI

from inator_backend_kit.equipment import EquipmentRouterConfig, create_equipment_router
from inator_backend_kit.errors import ErrorKind, NotFoundError
from inator_backend_kit.http_errors import (
    application_error_http_spec,
    install_application_error_handler,
)
from inator_backend_kit.testing import asgi_client
from tests.test_equipment_http import (
    API_KEY,
    CoffeeProvider,
    EquipmentStateHub,
    ManualProvider,
    MemoryStore,
    MemoryUnitOfWork,
    ProviderRegistry,
)

APP_CATALOG = {"thing.not_found": application_error_http_spec(ErrorKind.NOT_FOUND)}
MISSING = "019a0000-0000-7000-8000-000000000001"


def _app() -> FastAPI:
    store = MemoryStore()
    app = FastAPI()
    install_application_error_handler(app, catalog=APP_CATALOG)
    api = APIRouter(prefix="/api")
    api.include_router(
        create_equipment_router(
            EquipmentRouterConfig(
                registry=ProviderRegistry([CoffeeProvider(), ManualProvider()]),
                get_unit_of_work=lambda: lambda: MemoryUnitOfWork(store),
                stream_recheck=lambda: None,
                state=EquipmentStateHub(),
                may_change_secrets=lambda: False,
                test_timeout_seconds=0.5,
                stream_refresh_seconds=0.05,
            )
        )
    )

    @api.get("/things/{thing_id}")
    async def get_thing(thing_id: str) -> dict[str, Any]:
        raise NotFoundError("thing.not_found", "No such thing")

    app.include_router(api)
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        ("GET", f"/api/equipment/{MISSING}", None, 404, "equipment.not_found"),
        ("DELETE", f"/api/equipment/{MISSING}", None, 404, "equipment.not_found"),
        ("GET", f"/api/equipment/{MISSING}/diagnostics", None, 404, "equipment.not_found"),
        (
            "GET",
            f"/api/equipment/{MISSING}/diagnostics/events",
            None,
            404,
            "equipment.not_found",
        ),
        (
            "POST",
            "/api/equipment",
            {"provider_id": "nope", "name": "x"},
            400,
            "equipment.provider_unknown",
        ),
        (
            "POST",
            "/api/equipment",
            {"provider_id": "manual", "name": "x", "config": {"host": "h"}},
            400,
            "equipment.config_invalid",
        ),
        (
            "POST",
            "/api/equipment",
            {
                "provider_id": "delonghi.ecam",
                "name": "Eletta",
                "config": {"host": "coffee.local", "api_key": API_KEY},
            },
            403,
            "equipment.secret_forbidden",
        ),
    ],
)
async def test_a_refusal_answers_its_status_without_the_catalog_merged(
    method: str, path: str, body: Any, status: int, code: str
) -> None:
    async with asgi_client(_app(), raise_app_exceptions=False) as http:
        answer = await http.request(method, path, json=body)

    assert answer.status_code == status, answer.text
    assert answer.json()["detail"]["code"] == code


@pytest.mark.asyncio
async def test_the_applications_own_catalog_still_answers_its_errors() -> None:
    async with asgi_client(_app(), raise_app_exceptions=False) as http:
        answer = await http.get("/api/things/x")

    assert answer.status_code == 404
    assert answer.json()["detail"]["code"] == "thing.not_found"
