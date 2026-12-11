from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit import (
    ApiTokenMixin,
    AuthUserMixin,
    BackendDependencies,
    IntegerUserWorkspaceMixin,
    IntegerWorkspaceMembershipMixin,
    InviteCodeMixin,
    SecurityConfig,
    WorkspaceConfig,
    WorkspaceListOut,
    create_auth_bundle,
    create_workspaces_router,
    make_workspace_me_extra,
    uuid7,
)


class Base(DeclarativeBase):
    pass


class User(AuthUserMixin, Base):
    __tablename__ = "users"


class Workspace(IntegerUserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(IntegerWorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class Invite(InviteCodeMixin, Base):
    __tablename__ = "invites"


class ApiToken(ApiTokenMixin, Base):
    __tablename__ = "api_tokens"


async def unused_db():
    yield SimpleNamespace()


async def current_user():
    return User(
        id=7,
        username="jordan",
        email="jordan@example.test",
        password_hash="unused",
        avatar_url=None,
        locale="uk-UA",
        is_admin=False,
    )


async def current_workspace():
    return SimpleNamespace(id="01901901-1111-7222-8333-444444444444")


def dependencies() -> BackendDependencies:
    return BackendDependencies(
        security=SecurityConfig(secret="test-secret-that-is-at-least-32-bytes-long"),
        get_db=unused_db,
        get_jwt_user=current_user,
        get_current_user=current_user,
        get_api_token_user=current_user,
        user_id_parser=int,
    )


def resolve_schema(document: dict[str, Any], schema: dict[str, Any]) -> dict[str, Any]:
    if "$ref" not in schema:
        return schema
    name = schema["$ref"].rsplit("/", 1)[-1]
    return document["components"]["schemas"][name]


def response_schema(
    document: dict[str, Any],
    path: str,
    method: str,
) -> dict[str, Any]:
    return document["paths"][path][method]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]


def route_response_model(router: Any, suffix: str, method: str) -> Any:
    return next(
        route.response_model
        for route in router.routes
        if route.path.endswith(suffix) and method in route.methods
    )


def test_shared_routes_publish_concrete_openapi_response_contracts() -> None:
    me_extra = make_workspace_me_extra(Workspace, Membership)
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies(),
        token_prefix="mv_",
        profile_fields=("avatar_url", "locale", "email"),
        me_extra_fn=me_extra,
        get_current_workspace=current_workspace,
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(bundle.invites_router)
    app.include_router(bundle.tokens_router)
    app.include_router(
        create_workspaces_router(
            WorkspaceConfig(
                workspace_model=Workspace,
                membership_model=Membership,
                get_db=unused_db,
                get_current_user=current_user,
            )
        )
    )
    document = app.openapi()

    for method in ("get", "patch"):
        schema = resolve_schema(
            document,
            response_schema(document, "/auth/me", method),
        )
        assert {
            "id",
            "username",
            "is_admin",
            "avatar_url",
            "locale",
            "email",
            "workspaces",
            "default_workspace_id",
        }.issubset(schema["properties"])
        assert schema["properties"]["id"]["type"] == "integer"

    invite_list = response_schema(document, "/invites", "get")
    invite = resolve_schema(document, invite_list["items"])
    assert set(invite["properties"]) == {
        "code",
        "note",
        "status",
        "created",
        "expires",
        "redeemed_at",
        "redeemed_as",
        "revoked_at",
    }

    whoami = resolve_schema(document, response_schema(document, "/tokens/whoami", "get"))
    assert set(whoami["properties"]) == {
        "username",
        "via",
        "token_name",
        "token_expires_at",
        "workspace_id",
    }
    assert whoami.get("additionalProperties") is False

    token_list = response_schema(document, "/tokens", "get")
    token = resolve_schema(document, token_list["items"])
    assert {
        "id",
        "name",
        "prefix",
        "last4",
        "created",
        "last_used",
        "expires",
        "status",
        "workspace_id",
    }.issubset(token["properties"])
    assert token["properties"]["workspace_id"]["format"] == "uuid"

    created_token = resolve_schema(
        document,
        response_schema(document, "/tokens", "post"),
    )
    assert "plaintext" in created_token["properties"]

    workspaces = resolve_schema(
        document,
        response_schema(document, "/workspaces", "get"),
    )
    assert set(workspaces["properties"]) == {
        "workspaces",
        "default_workspace_id",
    }

    for path, method in (
        ("/auth/me", "get"),
        ("/auth/me", "patch"),
        ("/invites", "get"),
        ("/invites", "post"),
        ("/tokens", "get"),
        ("/tokens", "post"),
        ("/workspaces", "get"),
    ):
        schema = response_schema(document, path, method)
        target = schema["items"] if schema.get("type") == "array" else schema
        resolved = resolve_schema(document, target)
        assert resolved.get("properties"), (path, method, resolved)


def test_the_workspace_kind_is_published_as_its_two_values() -> None:
    # A client generated from the document gets 'personal' | 'shared' for
    # every workspace it is handed, in the list and in /auth/me, instead of
    # a string it has to narrow by hand.
    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies(),
        token_prefix="mv_",
        me_extra_fn=make_workspace_me_extra(Workspace, Membership),
        get_current_workspace=current_workspace,
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)
    app.include_router(
        create_workspaces_router(
            WorkspaceConfig(
                workspace_model=Workspace,
                membership_model=Membership,
                get_db=unused_db,
                get_current_user=current_user,
            )
        )
    )
    document = app.openapi()

    for path in ("/workspaces", "/auth/me"):
        listing = resolve_schema(document, response_schema(document, path, "get"))
        workspace = resolve_schema(document, listing["properties"]["workspaces"]["items"])
        assert workspace["properties"]["kind"]["enum"] == ["personal", "shared"], path

    listed = WorkspaceListOut.model_validate(
        {
            "workspaces": [
                {"id": str(uuid7()), "name": "Mine", "kind": "personal", "role": "owner"},
                {"id": str(uuid7()), "name": "Team", "kind": "shared", "role": "viewer"},
            ],
            "default_workspace_id": None,
        }
    )
    assert [workspace.kind for workspace in listed.workspaces] == ["personal", "shared"]


@pytest.mark.asyncio
async def test_dynamic_me_response_preserves_untyped_project_extras() -> None:
    async def me_extra(user: Any, db: Any) -> dict[str, Any]:
        return {"domain": {"enabled": True}, "feature_flags": ["ratings"]}

    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies(),
        token_prefix="mv_",
        profile_fields=("locale", "email"),
        me_extra_fn=me_extra,
        get_current_workspace=current_workspace,
    )
    app = FastAPI()
    app.include_router(bundle.auth_router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.get("/auth/me")

    assert response.status_code == 200
    assert response.json() == {
        "id": 7,
        "username": "jordan",
        "is_admin": False,
        "locale": "uk-UA",
        "email": "jordan@example.test",
        "domain": {"enabled": True},
        "feature_flags": ["ratings"],
    }


def test_bundle_forwards_application_response_model_overrides() -> None:
    class CustomMe(BaseModel):
        id: int
        username: str
        is_admin: bool
        tenant: str

    class CustomInvite(BaseModel):
        code: str
        label: str

    class CustomToken(BaseModel):
        id: str
        audience: str

    class CustomCreatedToken(CustomToken):
        plaintext: str

    bundle = create_auth_bundle(
        user_model=User,
        invite_model=Invite,
        token_model=ApiToken,
        dependencies=dependencies(),
        token_prefix="mv_",
        profile_fields=(),
        get_current_workspace=current_workspace,
        me_response_model=CustomMe,
        invite_response_model=CustomInvite,
        token_response_model=CustomToken,
        token_create_response_model=CustomCreatedToken,
    )

    assert route_response_model(bundle.auth_router, "/me", "GET") is CustomMe
    assert route_response_model(bundle.auth_router, "/me", "PATCH") is CustomMe
    assert (
        route_response_model(bundle.invites_router, "/invites", "POST") is CustomInvite
    )
    assert (
        route_response_model(bundle.tokens_router, "/tokens", "POST")
        is CustomCreatedToken
    )
    listed = route_response_model(bundle.tokens_router, "/tokens", "GET")
    assert listed == list[CustomToken]
