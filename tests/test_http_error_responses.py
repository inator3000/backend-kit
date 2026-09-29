"""A route's published responses carry the application errors it really returns."""

from __future__ import annotations

from typing import Any

import jsonschema
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from inator_backend_kit import (
    ApplicationError,
    ConflictError,
    ErrorKind,
    NotFoundError,
    UnavailableError,
    application_error_http_spec,
    application_error_responses,
    install_application_error_handler,
)
from inator_backend_kit.http_errors import render_application_error_message


def _locked_detail(error: ApplicationError) -> dict[str, str]:
    return {"state": "locked", "text": error.message}


CATALOG = {
    "mail.account_not_found": application_error_http_spec(ErrorKind.NOT_FOUND),
    "mail.workspace_not_found": application_error_http_spec(ErrorKind.NOT_FOUND),
    "mail.token_replaced": application_error_http_spec(
        ErrorKind.CONFLICT, detail_renderer=render_application_error_message
    ),
    "mail.stale": application_error_http_spec(ErrorKind.CONFLICT),
    "mail.locked": application_error_http_spec(
        ErrorKind.CONFLICT, status_code=423, detail_renderer=_locked_detail
    ),
    "mail.upstream": application_error_http_spec(ErrorKind.UNAVAILABLE, status_code=502),
    "mail.bad_cursor": application_error_http_spec(ErrorKind.INVALID_INPUT, status_code=422),
}

RAISED: dict[str, ApplicationError] = {
    "mail.account_not_found": NotFoundError("mail.account_not_found", "No such account", params={"login": "a@b"}),
    "mail.workspace_not_found": NotFoundError("mail.workspace_not_found", "No such workspace"),
    "mail.token_replaced": ConflictError("mail.token_replaced", "The token was replaced"),
    "mail.stale": ConflictError("mail.stale", "Stale"),
    "mail.locked": ConflictError("mail.locked", "Locked"),
    "mail.upstream": UnavailableError("mail.upstream", "Graph is down"),
}
ROUTE_CODES = tuple(RAISED) + ("mail.bad_cursor",)


def _app() -> FastAPI:
    app = FastAPI()
    install_application_error_handler(app, catalog=CATALOG)

    @app.post("/mail/read", responses=application_error_responses(CATALOG, *ROUTE_CODES))
    async def read_mail(code: str, limit: int = 10) -> dict[str, str]:
        raise RAISED[code]

    return app


def _documented(app: FastAPI) -> dict[str, Any]:
    return app.openapi()["paths"]["/mail/read"]["post"]["responses"]


def test_every_status_the_route_can_answer_is_published_with_its_codes() -> None:
    responses = _documented(_app())

    assert sorted(responses) == ["200", "404", "409", "422", "423", "502"]
    assert responses["404"]["description"] == (
        "Application error: mail.account_not_found, mail.workspace_not_found"
    )
    assert responses["409"]["description"] == "Application error: mail.stale, mail.token_replaced"


@pytest.mark.parametrize("code", sorted(RAISED))
def test_the_real_error_body_matches_the_published_schema(code: str) -> None:
    app = _app()
    documented = _documented(app)

    response = TestClient(app).post("/mail/read", params={"code": code})

    entry = documented[str(response.status_code)]
    assert code in entry["description"]
    jsonschema.validate(response.json(), entry["content"]["application/json"]["schema"])


def test_the_canonical_body_lists_its_codes_as_an_enum() -> None:
    schema = _documented(_app())["404"]["content"]["application/json"]["schema"]
    detail = schema["properties"]["detail"]

    assert detail["properties"]["code"]["enum"] == ["mail.account_not_found", "mail.workspace_not_found"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"detail": {"code": "other", "message": "x"}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"detail": "No such account"}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {"detail": {"code": "mail.account_not_found", "message": "x", "status": 404}}, schema
        )


def test_a_status_with_two_body_shapes_accepts_either_and_nothing_else() -> None:
    schema = _documented(_app())["409"]["content"]["application/json"]["schema"]

    jsonschema.validate({"detail": "The token was replaced"}, schema)
    jsonschema.validate({"detail": {"code": "mail.stale", "message": "Stale"}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"detail": {"code": "mail.token_replaced", "message": "x"}}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"detail": 409}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"message": "Stale"}, schema)


def test_fastapi_keeps_documenting_its_own_validation_error() -> None:
    app = _app()
    responses = _documented(app)

    assert responses["422"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/HTTPValidationError"
    }
    assert "HTTPValidationError" in app.openapi()["components"]["schemas"]
    assert "mail.bad_cursor" not in str(responses)


def test_a_code_missing_from_the_catalog_is_refused() -> None:
    with pytest.raises(ValueError, match="'mail.typo'"):
        application_error_responses(CATALOG, "mail.account_not_found", "mail.typo")


def test_no_codes_publish_nothing() -> None:
    assert application_error_responses(CATALOG) == {}
