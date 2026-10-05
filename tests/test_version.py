from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.version import (
    LOCAL_VERSION,
    get_app_version,
    make_version_router,
)
from inator_backend_kit.wiring import AuthBundle


def test_version_file_is_the_primary_runtime_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.0.2+150.g9c6611b4\n", encoding="utf-8")
    monkeypatch.setenv("APP_VERSION", "9.9.9")

    assert get_app_version(version_file) == "1.0.2+150.g9c6611b4"


def test_environment_and_local_version_are_explicit_fallbacks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_file = tmp_path / "VERSION"
    monkeypatch.setenv("APP_VERSION", "1.1.0-rc.1")
    assert get_app_version(missing_file) == "1.1.0-rc.1"

    monkeypatch.delenv("APP_VERSION")
    assert get_app_version(missing_file) == LOCAL_VERSION


@pytest.mark.parametrize(
    "version",
    (
        "",
        "v1.2.3",
        "1.2",
        "01.2.3",
        "1.2.3-01",
        "1.2.3+",
        "1.2.3 invalid",
    ),
)
def test_invalid_runtime_versions_are_rejected(
    version: str,
    tmp_path: Path,
) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text(version, encoding="utf-8")

    with pytest.raises(ValueError, match="valid SemVer"):
        get_app_version(version_file)


@pytest.mark.asyncio
async def test_version_router_returns_only_the_canonical_version(
    tmp_path: Path,
) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.1.0", encoding="utf-8")
    app = FastAPI()
    app.include_router(make_version_router(version_file=version_file))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/version")

    assert response.status_code == 200
    assert response.json() == {"version": "1.1.0"}


@pytest.mark.asyncio
async def test_app_setup_uses_runtime_version_for_endpoint_and_openapi(
    tmp_path: Path,
) -> None:
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.0.2+150.g9c6611b4", encoding="utf-8")
    empty_router = APIRouter()

    async def get_db():
        if False:
            yield None

    app = FastAPI(title="test app", version="stale")
    setup_inator_app(
        app,
        auth=AuthBundle(empty_router, empty_router, empty_router),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        version_file=version_file,
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        version_response = await client.get("/api/version")
        openapi_response = await client.get("/openapi.json")

    assert version_response.json() == {"version": "1.0.2+150.g9c6611b4"}
    assert openapi_response.json()["info"]["version"] == "1.0.2+150.g9c6611b4"


@pytest.mark.asyncio
async def test_version_answers_head_like_get(
    tmp_path: Path,
) -> None:
    # Uptime monitors probe with HEAD; the version endpoint must not refuse
    # it with 405 while /health and /ready answer.
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.1.0", encoding="utf-8")
    app = FastAPI()
    app.include_router(make_version_router(version_file=version_file))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        get_response = await client.get("/version")
        head_response = await client.head("/version")

    # The app emits the GET body for HEAD too; the server (uvicorn/h11) drops
    # it on the wire, so only the status and headers are the app's contract.
    assert head_response.status_code == 200
    assert head_response.headers["content-type"] == get_response.headers["content-type"]
    assert (
        head_response.headers["content-length"]
        == get_response.headers["content-length"]
    )
    # HEAD stays out of the schema: a GET/HEAD pair would share one operationId.
    assert set(app.openapi()["paths"]["/version"]) == {"get"}


@pytest.mark.asyncio
async def test_the_contract_names_the_version_answer_and_requires_its_field(
    tmp_path: Path,
) -> None:
    # A generated client reads `.version`; a bare string map would not say
    # that the key exists.
    version_file = tmp_path / "VERSION"
    version_file.write_text("1.2.3\n", encoding="utf-8")
    app = FastAPI()
    app.include_router(make_version_router(version_file=version_file))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        document = (await client.get("/openapi.json")).json()
        answer = (await client.get("/version")).json()

    listed = document["paths"]["/version"]["get"]["responses"]["200"]
    reference = listed["content"]["application/json"]["schema"]["$ref"]
    schema = document["components"]["schemas"][reference.rsplit("/", 1)[1]]
    assert schema["required"] == ["version"]
    assert schema["properties"]["version"]["type"] == "string"
    assert set(answer) == set(schema["properties"])
