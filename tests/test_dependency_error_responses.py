"""The OpenAPI document lists what a route answers before its handler runs.

Each case sends a real request that a kit dependency (or the body cap)
refuses, then requires the served document to describe exactly that answer:
its status on that operation, and a body schema the answer fits. The reverse
cases keep a status off an operation that cannot answer it.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel

from fastapi import APIRouter, Depends, FastAPI, Request
import httpx
import pytest
from sqlalchemy import Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit import (
    DependencyErrorResponse,
    IntegerUserWorkspaceMixin,
    IntegerWorkspaceMembershipMixin,
    WorkspaceConfig,
    WorkspaceRole,
    declare_dependency_error_responses,
    make_get_current_workspace,
    make_require_workspace_roles,
    make_workspace_operation_dependency,
    operation_context_from_workspace,
    uuid7,
    publish_dependency_error_responses,
)
from inator_backend_kit.app import setup_inator_app
from inator_backend_kit.errors import ErrorKind
from inator_backend_kit.http_errors import ApplicationErrorHttpSpec
from inator_backend_kit.http_error_responses import application_error_responses
from inator_backend_kit.deps import ACCESS_TOKEN_REFUSED, make_get_current_user
from inator_backend_kit.models import ApiTokenMixin
from inator_backend_kit.rate_limit import RATE_LIMITED, SlidingWindowRateLimiter
from inator_backend_kit.request_body_limits import RequestBodyLimits, request_body_limit
from inator_backend_kit.security import SecurityConfig
from inator_backend_kit.tokens import make_api_token_auth, make_jwt_or_token_auth
from inator_backend_kit.wiring import AuthBundle


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String)


class Workspace(IntegerUserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(IntegerWorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class ApiToken(ApiTokenMixin, Base):
    __tablename__ = "api_tokens"


class _Result:
    def __init__(self, rows: list[tuple[object, object]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[object, object]]:
        return self._rows

    def one_or_none(self) -> tuple[object, object] | None:
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self) -> object | None:
        return None


class _Memberships:
    """The session the workspace dependency reads: one scripted answer."""

    def __init__(self) -> None:
        self.rows: list[tuple[object, object]] = []
        self.info: dict[str, object] = {}

    async def execute(self, _statement: object) -> _Result:
        return _Result(self.rows)


_THING_CATALOG = {
    "thing_not_found": ApplicationErrorHttpSpec(ErrorKind.NOT_FOUND, 404),
}


class _LegacyError(BaseModel):
    detail: str


def _message_body() -> dict[str, Any]:
    """The ``{"detail": "<message>"}`` body, written out by an application."""

    return {
        "type": "object",
        "required": ["detail"],
        "properties": {"detail": {"type": "string"}},
    }


def _traced_body() -> dict[str, Any]:
    """An application body that carries more than ``detail``."""

    return {
        "type": "object",
        "required": ["detail"],
        "properties": {"detail": {"type": "string"}, "trace_id": {"type": "string"}},
    }


def _closed_body() -> dict[str, Any]:
    """An application body that says more about itself than its ``detail``."""

    return {**_message_body(), "additionalProperties": False}


def _membership(role: str) -> tuple[Workspace, Membership]:
    workspace = Workspace(id=uuid7(), name="Shared", kind="shared")
    return workspace, Membership(workspace_id=workspace.id, user_id=1, role=role)


def _application(
    *,
    request_body_limits: RequestBodyLimits | None = RequestBodyLimits(),
) -> tuple[FastAPI, _Memberships]:
    memberships = _Memberships()

    async def get_db():
        yield memberships

    async def signed_in_user() -> User:
        return User(id=1, username="user")

    security = SecurityConfig(secret="x" * 48)
    jwt_user = make_get_current_user(User, get_db, security)
    api_token_user = make_api_token_auth(ApiToken, User, get_db)
    jwt_or_token_user = make_jwt_or_token_auth(User, ApiToken, get_db, security)
    workspace = make_get_current_workspace(
        WorkspaceConfig(
            workspace_model=Workspace,
            membership_model=Membership,
            get_db=get_db,
            get_current_user=signed_in_user,
        )
    )
    editor = make_require_workspace_roles(
        workspace, WorkspaceRole.OWNER, WorkspaceRole.EDITOR
    )
    operation = make_workspace_operation_dependency(
        workspace,
        get_db,
        project_operation=operation_context_from_workspace,
        close_authorization_transaction=False,
    )
    limiter = SlidingWindowRateLimiter(limit=1)
    checked_limiter = SlidingWindowRateLimiter(limit=1)
    own_limiter = SlidingWindowRateLimiter(limit=1)
    handler_limiter = SlidingWindowRateLimiter(limit=1)

    async def feature_enabled() -> None:
        return None

    declare_dependency_error_responses(
        feature_enabled,
        DependencyErrorResponse(403, "The feature is off", codes=("feature_off",)),
    )

    router = APIRouter(prefix="/api")

    @router.get("/public")
    async def public() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/jwt", dependencies=[Depends(jwt_user)])
    async def jwt_route() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/api-token", dependencies=[Depends(api_token_user)])
    async def api_token_route() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/either", dependencies=[Depends(jwt_or_token_user)])
    async def either_route() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/workspace", dependencies=[Depends(workspace)])
    async def workspace_route() -> dict[str, bool]:
        return {"ok": True}

    @router.post("/workspace/items", dependencies=[Depends(editor)])
    async def create_item() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/workspace/operation", dependencies=[Depends(operation)])
    async def read_through_operation() -> dict[str, bool]:
        return {"ok": True}

    @router.post("/workspace/operation", dependencies=[Depends(operation)])
    async def write_through_operation() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/limited", dependencies=[Depends(limiter)])
    async def limited() -> dict[str, bool]:
        return {"ok": True}

    @router.get("/limited-check", dependencies=[Depends(checked_limiter.check)])
    async def limited_check() -> dict[str, bool]:
        return {"ok": True}

    @router.post("/echo")
    async def echo(payload: list[int]) -> dict[str, int]:
        return {"items": len(payload)}

    @router.post("/small")
    @request_body_limit(64)
    async def small(payload: list[int]) -> dict[str, int]:
        return {"items": len(payload)}

    @router.get(
        "/own-401",
        dependencies=[Depends(jwt_user)],
        responses={401: {"description": "The application's own words"}},
    )
    async def own_401() -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/things/{thing_id}",
        dependencies=[Depends(workspace)],
        responses=application_error_responses(_THING_CATALOG, "thing_not_found"),
    )
    async def thing(thing_id: int) -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/legacy-things/{thing_id}",
        dependencies=[Depends(workspace)],
        responses={404: {"model": _LegacyError, "description": "No such thing"}},
    )
    async def legacy_thing(thing_id: int) -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/own-429",
        dependencies=[Depends(own_limiter)],
        responses={
            429: {
                "description": "The daily quota is spent",
                "headers": {
                    "X-Quota-Reset": {
                        "description": "When the quota opens again",
                        "schema": {"type": "string"},
                    }
                },
                "content": {"application/json": {"schema": _message_body()}},
            }
        },
    )
    async def own_429() -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/either-things/{thing_id}",
        dependencies=[Depends(workspace)],
        responses={
            404: {
                "description": "No such thing",
                "content": {
                    "application/json": {
                        "schema": {
                            "anyOf": [
                                {"$ref": "#/components/schemas/_LegacyError"},
                                _message_body(),
                            ]
                        }
                    }
                },
            }
        },
    )
    async def either_thing(thing_id: int) -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/traced-things/{thing_id}",
        dependencies=[Depends(workspace)],
        responses={
            404: {
                "description": "No such thing",
                "content": {"application/json": {"schema": _traced_body()}},
            }
        },
    )
    async def traced_thing(thing_id: int) -> dict[str, bool]:
        return {"ok": True}

    @router.get(
        "/closed-things/{thing_id}",
        dependencies=[Depends(workspace)],
        responses={
            404: {
                "description": "No such thing",
                "content": {"application/json": {"schema": _closed_body()}},
            }
        },
    )
    async def closed_thing(thing_id: int) -> dict[str, bool]:
        return {"ok": True}

    @router.get("/self-limited")
    async def self_limited(request: Request) -> dict[str, bool]:
        handler_limiter.check(request)
        return {"ok": True}

    declare_dependency_error_responses(self_limited, RATE_LIMITED)

    @router.get("/feature", dependencies=[Depends(feature_enabled)])
    async def feature() -> dict[str, bool]:
        return {"ok": True}

    app = FastAPI()
    empty = APIRouter()
    setup_inator_app(
        app,
        auth=AuthBundle(empty, empty, empty),
        get_db=get_db,
        invite_model=object,
        log_prefix="[test]",
        static_dir="/nonexistent-static-root",
        request_body_limits=request_body_limits,
    )
    # After setup, as applications include their routers.
    app.include_router(router)
    guarded = APIRouter()

    @guarded.get("/report")
    async def report() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(guarded, prefix="/api/guarded", dependencies=[Depends(jwt_user)])
    return app, memberships


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _documented(client: httpx.AsyncClient, method: str, path: str) -> dict[str, Any]:
    document = (await client.get("/openapi.json")).json()
    return document["paths"][path][method]["responses"]


def _detail_schemas(response: dict[str, Any]) -> list[dict[str, Any]]:
    detail = response["content"]["application/json"]["schema"]["properties"]["detail"]
    return detail.get("anyOf", [detail])


def _assert_answer_is_documented(
    answer: httpx.Response,
    responses: dict[str, Any],
) -> None:
    """The answer's status is listed and its body fits the listed schema."""

    documented = responses.get(str(answer.status_code))
    assert documented is not None, (answer.status_code, sorted(responses))
    assert documented["description"]
    detail = answer.json()["detail"]
    schemas = _detail_schemas(documented)
    if isinstance(detail, str):
        assert {"type": "string"} in schemas, schemas
        return
    canonical = next(schema for schema in schemas if schema.get("type") == "object")
    assert detail["code"] in canonical["properties"]["code"]["enum"]
    assert set(detail) <= set(canonical["properties"])
    assert set(canonical["required"]) <= set(detail)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "headers"),
    [
        ("/api/jwt", {}),
        ("/api/jwt", {"Authorization": "Bearer not-a-token"}),
        ("/api/api-token", {}),
        ("/api/either", {}),
        # The dependency is given to include_router, not to the route.
        ("/api/guarded/report", {}),
    ],
)
async def test_refused_credentials_answer_a_documented_401(
    path: str,
    headers: dict[str, str],
) -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        answer = await client.get(path, headers=headers)
        assert answer.status_code == 401
        _assert_answer_is_documented(answer, await _documented(client, "get", path))


@pytest.mark.asyncio
async def test_workspace_refusals_answer_documented_statuses() -> None:
    app, memberships = _application()
    async with _client(app) as client:
        responses = await _documented(client, "get", "/api/workspace")

        no_workspace = await client.get("/api/workspace")
        assert no_workspace.status_code == 403
        _assert_answer_is_documented(no_workspace, responses)

        bad_header = await client.get(
            "/api/workspace", headers={"X-Workspace-ID": "not-an-id"}
        )
        assert bad_header.status_code == 400
        _assert_answer_is_documented(bad_header, responses)

        foreign = await client.get(
            "/api/workspace", headers={"X-Workspace-ID": str(uuid7())}
        )
        assert foreign.status_code == 404
        _assert_answer_is_documented(foreign, responses)

        memberships.rows = [_membership("owner"), _membership("owner")]
        ambiguous = await client.get("/api/workspace")
        assert ambiguous.status_code == 400
        _assert_answer_is_documented(ambiguous, responses)

        # The token case needs a real API token; its code is listed with 401.
        assert "api_token_workspace_missing" in str(responses["401"])


@pytest.mark.asyncio
async def test_a_viewer_gets_a_documented_403_on_a_role_guarded_route() -> None:
    app, memberships = _application()
    memberships.rows = [_membership("viewer")]
    async with _client(app) as client:
        answer = await client.post("/api/workspace/items")
        assert answer.status_code == 403
        assert answer.json()["detail"]["code"] == "workspace_read_only"
        responses = await _documented(client, "post", "/api/workspace/items")
        _assert_answer_is_documented(answer, responses)
        # The route also inherits what resolving the workspace can answer.
        assert {"400", "403", "404"} <= set(responses)


@pytest.mark.asyncio
async def test_a_write_only_role_check_is_not_listed_on_the_read_method() -> None:
    app, memberships = _application()
    memberships.rows = [_membership("viewer")]
    async with _client(app) as client:
        refused = await client.post("/api/workspace/operation")
        assert refused.status_code == 403
        written = await _documented(client, "post", "/api/workspace/operation")
        _assert_answer_is_documented(refused, written)

        assert (await client.get("/api/workspace/operation")).status_code == 200
        read = await _documented(client, "get", "/api/workspace/operation")
        assert "workspace_read_only" not in str(read)
        # Reading still fails without a workspace, so 403 stays listed.
        assert "workspace_unavailable" in str(read["403"])


@pytest.mark.asyncio
async def test_a_role_the_kit_does_not_know_is_a_documented_403_on_the_read_method_too() -> None:
    # Only the read-only refusal depends on the method; a membership whose
    # role is not one of the kit's is refused on every method.
    app, memberships = _application()
    memberships.rows = [_membership("janitor")]
    async with _client(app) as client:
        refused = await client.get("/api/workspace/operation")
        read = await _documented(client, "get", "/api/workspace/operation")

    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "workspace_role_invalid"
    _assert_answer_is_documented(refused, read)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/limited",
        "/api/limited-check",
        # The handler checks the limit in its body and declares the refusal.
        "/api/self-limited",
    ],
)
async def test_a_rate_limited_route_answers_a_documented_429(path: str) -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        assert (await client.get(path)).status_code == 200
        answer = await client.get(path)
        assert answer.status_code == 429
        responses = await _documented(client, "get", path)
        _assert_answer_is_documented(answer, responses)
        assert set(responses["429"]["headers"]) == {"Retry-After"}
        assert "retry-after" in answer.headers


@pytest.mark.asyncio
async def test_an_oversized_body_answers_a_documented_413_with_the_route_limit() -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        default = await client.post("/api/echo", json=[1] * 600_000)
        assert default.status_code == 413
        responses = await _documented(client, "post", "/api/echo")
        _assert_answer_is_documented(default, responses)
        assert str(default.json()["detail"]["params"]["max_bytes"]) in (
            responses["413"]["description"]
        )

        small = await client.post("/api/small", json=[1] * 100)
        assert small.status_code == 413
        responses = await _documented(client, "post", "/api/small")
        _assert_answer_is_documented(small, responses)
        assert small.json()["detail"]["params"]["max_bytes"] == 64
        assert "64 bytes" in responses["413"]["description"]
        # The default policy has an idle timeout, so a stalled body is a 408.
        assert "request_body_timeout" in str(responses["408"])


@pytest.mark.asyncio
async def test_statuses_stay_off_operations_that_cannot_answer_them() -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        public = await _documented(client, "get", "/api/public")
        assert set(public) == {"200"}
        # No body is read, so the body cap never answers.
        jwt = await _documented(client, "get", "/api/jwt")
        assert set(jwt) == {"200", "401"}
        # A body, but no credentials and no workspace.
        echo = await _documented(client, "post", "/api/echo")
        assert set(echo) == {"200", "408", "413", "422", "503"}
        limited = await _documented(client, "get", "/api/limited")
        assert set(limited) == {"200", "429"}


@pytest.mark.asyncio
async def test_body_statuses_follow_the_installed_policy() -> None:
    app, _memberships = _application(request_body_limits=None)
    async with _client(app) as client:
        assert (await client.post("/api/echo", json=[1] * 600_000)).status_code == 200
        assert set(await _documented(client, "post", "/api/echo")) == {"200", "422"}

    app, _memberships = _application(
        request_body_limits=RequestBodyLimits(
            idle_timeout_seconds=None, max_held_bytes=None, max_parsed_bytes=None
        )
    )
    async with _client(app) as client:
        assert set(await _documented(client, "post", "/api/echo")) == {
            "200",
            "413",
            "422",
        }


@pytest.mark.asyncio
async def test_a_status_the_route_documents_itself_also_lists_the_dependency_refusal() -> None:
    # A route that follows the contract and documents its own 404 would
    # otherwise publish half: its own code, not the workspace's.
    app, _memberships = _application()
    async with _client(app) as client:
        responses = await _documented(client, "get", "/api/things/{thing_id}")
        foreign = await client.get("/api/things/1", headers={"X-Workspace-ID": str(uuid7())})

    assert foreign.status_code == 404
    assert foreign.json()["detail"]["code"] == "workspace_not_found"
    _assert_answer_is_documented(foreign, responses)
    listed = {
        code
        for schema in _detail_schemas(responses["404"])
        for code in schema["properties"]["code"]["enum"]
    }
    assert listed == {"thing_not_found", "workspace_not_found"}
    assert "thing_not_found" in responses["404"]["description"]
    assert "workspace_not_found" in responses["404"]["description"]


@pytest.mark.asyncio
async def test_a_documented_body_of_another_shape_stays_next_to_the_dependency_refusal() -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        document = (await client.get("/openapi.json")).json()
        foreign = await client.get(
            "/api/legacy-things/1", headers={"X-Workspace-ID": str(uuid7())}
        )

    documented = document["paths"]["/api/legacy-things/{thing_id}"]["get"]["responses"]["404"]
    own, refusal = documented["content"]["application/json"]["schema"]["anyOf"]
    assert own == {"$ref": "#/components/schemas/_LegacyError"}
    assert foreign.status_code == 404
    assert foreign.json()["detail"]["code"] in refusal["properties"]["detail"]["properties"]["code"]["enum"]
    assert documented["description"].startswith("No such thing")
    assert "workspace_not_found" in documented["description"]


@pytest.mark.asyncio
async def test_a_429_the_route_documents_itself_still_tells_the_client_when_to_retry() -> None:
    # 429 is the one refusal a client retries; a route that documents its own
    # 429 must not lose the limiter's Retry-After from the contract.
    app, _memberships = _application()
    async with _client(app) as client:
        assert (await client.get("/api/own-429")).status_code == 200
        answer = await client.get("/api/own-429")
        responses = await _documented(client, "get", "/api/own-429")

    assert answer.status_code == 429
    assert "retry-after" in answer.headers
    assert set(responses["429"]["headers"]) == {"Retry-After", "X-Quota-Reset"}
    assert responses["429"]["headers"]["X-Quota-Reset"]["description"] == (
        "When the quota opens again"
    )
    _assert_answer_is_documented(answer, responses)
    # Both sides answer {"detail": "<message>"}: one alternative, not two.
    assert responses["429"]["content"]["application/json"]["schema"] == _message_body()
    assert responses["429"]["description"].startswith("The daily quota is spent")


@pytest.mark.asyncio
async def test_alternatives_the_route_wrote_itself_gain_the_refusal_as_one_more() -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        document = (await client.get("/openapi.json")).json()
        foreign = await client.get(
            "/api/either-things/1", headers={"X-Workspace-ID": str(uuid7())}
        )

    documented = document["paths"]["/api/either-things/{thing_id}"]["get"]["responses"]["404"]
    legacy, message, refusal = documented["content"]["application/json"]["schema"]["anyOf"]
    assert legacy == {"$ref": "#/components/schemas/_LegacyError"}
    assert message == _message_body()
    assert foreign.status_code == 404
    assert foreign.json()["detail"]["code"] in (
        refusal["properties"]["detail"]["properties"]["code"]["enum"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("resource", "body"),
    [("traced-things", _traced_body()), ("closed-things", _closed_body())],
)
async def test_a_documented_body_that_is_more_than_a_bare_detail_is_kept_whole(
    resource: str,
    body: dict[str, Any],
) -> None:
    # Merging it as a bare {"detail": ...} body would drop what the
    # application wrote beyond ``detail`` from the contract.
    app, _memberships = _application()
    async with _client(app) as client:
        document = (await client.get("/openapi.json")).json()
        foreign = await client.get(
            f"/api/{resource}/1", headers={"X-Workspace-ID": str(uuid7())}
        )

    documented = document["paths"][f"/api/{resource}/{{thing_id}}"]["get"]["responses"]["404"]
    own, refusal = documented["content"]["application/json"]["schema"]["anyOf"]
    assert own == body
    assert foreign.status_code == 404
    assert foreign.json()["detail"]["code"] in (
        refusal["properties"]["detail"]["properties"]["code"]["enum"]
    )


@pytest.mark.asyncio
async def test_a_status_documented_without_a_body_keeps_its_words_and_names_the_refusal() -> None:
    # The application said nothing about its own body, so the document must
    # not claim every 401 of the route has the dependency's shape.
    app, _memberships = _application()
    async with _client(app) as client:
        responses = await _documented(client, "get", "/api/own-401")

    assert set(responses["401"]) == {"description"}
    assert responses["401"]["description"].startswith("The application's own words")
    assert ACCESS_TOKEN_REFUSED.description in responses["401"]["description"]


@pytest.mark.asyncio
async def test_an_application_dependency_can_declare_its_own_refusal() -> None:
    app, _memberships = _application()
    async with _client(app) as client:
        responses = await _documented(client, "get", "/api/feature")
        assert responses["403"]["description"] == "The feature is off"
        assert _detail_schemas(responses["403"])[0]["properties"]["code"]["enum"] == [
            "feature_off"
        ]


def test_the_exported_document_matches_the_served_one_and_survives_a_rebuild() -> None:
    app, _memberships = _application()
    first = app.openapi()
    assert app.openapi() is first
    assert "401" in first["paths"]["/api/jwt"]["get"]["responses"]

    # An application that changes its routes resets the cached document.
    app.openapi_schema = None
    rebuilt = app.openapi()
    assert rebuilt is not first
    assert rebuilt == first


def test_publishing_into_a_completed_document_changes_nothing() -> None:
    # An application that builds its document itself may run the hook's
    # function on a document that already went through it.
    limits = RequestBodyLimits()
    app, _memberships = _application(request_body_limits=limits)
    document = app.openapi()
    before = copy.deepcopy(document)

    publish_dependency_error_responses(app, document, request_body_limits=limits)

    assert document == before


def test_a_declaration_needs_a_real_error_status_and_a_description() -> None:
    with pytest.raises(ValueError):
        DependencyErrorResponse(200, "not an error")
    with pytest.raises(ValueError):
        DependencyErrorResponse(403, "")
    with pytest.raises(TypeError):
        declare_dependency_error_responses(SimpleNamespace())
