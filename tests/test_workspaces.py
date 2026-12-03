from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import Integer, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from starlette.requests import Request

from inator_backend_kit import (
    IntegerUserWorkspaceMixin,
    IntegerWorkspaceMembershipMixin,
    OperationContext,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceRole,
    make_get_current_workspace,
    make_personal_workspace_provisioner,
    make_require_workspace_roles,
    make_workspace_operation_dependency,
    operation_context_from_workspace,
    set_request_auth_context,
    uuid7,
    workspace_me_payload,
)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class Workspace(IntegerUserWorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(IntegerWorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


class FakeResult:
    def __init__(
        self,
        *,
        rows: list[tuple[object, object]] | None = None,
        row: tuple[object, object] | None = None,
        scalar: object | None = None,
    ) -> None:
        self._rows = rows or []
        self._row = row
        self._scalar = scalar

    def all(self):
        return self._rows

    def one_or_none(self):
        return self._row

    def scalar_one_or_none(self):
        return self._scalar


class FakeSession:
    def __init__(self, *results: FakeResult) -> None:
        self.results = list(results)
        self.statements = []
        self.added = []
        self.flush_calls = 0
        self.info = {}

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)

    def add(self, value) -> None:
        self.added.append(value)

    async def flush(self) -> None:
        self.flush_calls += 1
        for value in self.added:
            if isinstance(value, Workspace) and value.id is None:
                value.id = uuid7()


async def unused_dependency():
    raise AssertionError("FastAPI dependency should be passed explicitly in tests")


def make_request(
    headers: dict[str, str] | None = None,
    *,
    method: str = "GET",
) -> Request:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": raw_headers,
            "client": ("test", 1),
            "server": ("test", 443),
        }
    )


def config() -> WorkspaceConfig:
    return WorkspaceConfig(
        workspace_model=Workspace,
        membership_model=Membership,
        get_db=unused_dependency,
        get_current_user=unused_dependency,
    )


def test_workspace_context_projects_to_verified_application_scalars() -> None:
    user, workspace, membership = entities(role="editor")
    context = WorkspaceContext(
        workspace,
        membership,
        user,
        auth=SimpleNamespace(kind="api_token"),
    )

    operation = operation_context_from_workspace(
        context,
        request_id="request-1",
    )

    assert operation.actor_id == user.id
    assert operation.workspace_id == workspace.id
    assert operation.role == "editor"
    assert operation.auth_kind == "api_token"
    assert operation.request_id == "request-1"


def test_workspace_context_projection_allows_bounded_role_and_auth_overrides() -> None:
    user, workspace, membership = entities(role="owner")

    operation = operation_context_from_workspace(
        WorkspaceContext(workspace, membership, user),
        role="admin",
        auth_kind="jwt",
    )

    assert operation.role == "admin"
    assert operation.auth_kind == "jwt"


@pytest.mark.asyncio
async def test_workspace_operation_dependency_enforces_write_roles_by_method() -> None:
    user, workspace, viewer_membership = entities(role="viewer")
    viewer = WorkspaceContext(workspace, viewer_membership, user)
    dependency = make_workspace_operation_dependency(
        unused_dependency,
        unused_dependency,
    )

    read_db = FakeSession()
    read_operation = await dependency(
        make_request(method="GET"),
        workspace=viewer,
        db=read_db,
    )

    assert read_operation.actor_id == user.id
    assert read_operation.workspace_id == workspace.id
    assert read_operation.role == "viewer"
    assert read_db.info["inator_actor_id"] == user.id
    assert read_db.info["inator_workspace_id"] == workspace.id

    denied_db = FakeSession()
    with pytest.raises(HTTPException) as denied:
        await dependency(
            make_request(method="POST"),
            workspace=viewer,
            db=denied_db,
        )
    assert denied.value.status_code == 403
    assert denied.value.detail["code"] == "workspace_read_only"
    assert denied_db.info == {}

    editor_membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role="editor",
    )
    editor_operation = await dependency(
        make_request(method="PATCH"),
        workspace=WorkspaceContext(workspace, editor_membership, user),
        db=FakeSession(),
    )
    assert editor_operation.role == "editor"


@pytest.mark.asyncio
async def test_workspace_operation_dependency_closes_auth_read_before_audit() -> None:
    user, workspace, membership = entities(role="editor")
    state: dict[str, object] = {}

    def project(context: WorkspaceContext):
        state["projected"] = True
        return operation_context_from_workspace(context, role="operator")

    async def bind_after_boundary(db, operation) -> None:
        assert state["projected"] is True
        assert db.in_transaction() is False
        state["bound"] = operation

    dependency = make_workspace_operation_dependency(
        unused_dependency,
        unused_dependency,
        project_operation=project,
        close_authorization_transaction=True,
        audit_binder=bind_after_boundary,
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            await db.execute(select(1))
            assert db.in_transaction() is True

            operation = await dependency(
                make_request(method="POST"),
                workspace=WorkspaceContext(workspace, membership, user),
                db=db,
            )

            assert operation.role == "operator"
            assert state["bound"] is operation
            assert db.in_transaction() is False
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_workspace_operation_dependency_rejects_non_scalar_projection() -> None:
    user, workspace, membership = entities()
    dependency = make_workspace_operation_dependency(
        unused_dependency,
        unused_dependency,
        project_operation=lambda context: context,
        audit_binder=None,
    )

    with pytest.raises(TypeError, match="must return an OperationContext"):
        await dependency(
            make_request(method="GET"),
            workspace=WorkspaceContext(workspace, membership, user),
            db=FakeSession(),
        )


@pytest.mark.parametrize("mismatched_field", ("actor_id", "workspace_id"))
@pytest.mark.asyncio
async def test_workspace_operation_dependency_rejects_scope_reprojection_before_boundary(
    mismatched_field: str,
) -> None:
    user, workspace, membership = entities(role="editor")
    audit_calls: list[OperationContext] = []

    def project(context: WorkspaceContext) -> OperationContext:
        verified = operation_context_from_workspace(context)
        return OperationContext(
            actor_id=(
                user.id + 1 if mismatched_field == "actor_id" else verified.actor_id
            ),
            workspace_id=(
                uuid7() if mismatched_field == "workspace_id" else verified.workspace_id
            ),
            role=verified.role,
            auth_kind=verified.auth_kind,
        )

    async def bind_audit(_db, operation: OperationContext) -> None:
        audit_calls.append(operation)

    dependency = make_workspace_operation_dependency(
        unused_dependency,
        unused_dependency,
        project_operation=project,
        close_authorization_transaction=True,
        audit_binder=bind_audit,
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            await db.execute(select(1))
            assert db.in_transaction() is True

            with pytest.raises(ValueError, match=mismatched_field):
                await dependency(
                    make_request(method="POST"),
                    workspace=WorkspaceContext(workspace, membership, user),
                    db=db,
                )

            assert db.in_transaction() is True
            assert audit_calls == []
    finally:
        await engine.dispose()


def test_workspace_header_is_part_of_openapi_contract() -> None:
    dependency = make_get_current_workspace(config())
    app = FastAPI()

    @app.get("/domain", dependencies=[Depends(dependency)])
    async def domain_route():
        return {"ok": True}

    parameters = app.openapi()["paths"]["/domain"]["get"]["parameters"]
    header = next(parameter for parameter in parameters if parameter["name"] == "X-Workspace-ID")
    assert header["in"] == "header"
    assert header["required"] is False


def entities(*, user_id: int = 1, role: str = "owner"):
    user = User(id=user_id)
    workspace = Workspace(
        id=uuid7(),
        name="Personal",
        kind="personal",
        personal_owner_user_id=user_id,
    )
    membership = Membership(
        workspace_id=workspace.id,
        user_id=user_id,
        role=role,
    )
    return user, workspace, membership


@pytest.mark.asyncio
async def test_single_membership_is_the_headerless_fallback() -> None:
    user, workspace, membership = entities()
    db = FakeSession(FakeResult(rows=[(workspace, membership)]))
    dependency = make_get_current_workspace(config())

    context = await dependency(make_request(), user=user, db=db)

    assert context.id == workspace.id
    assert context.actor_id == user.id
    assert context.role is WorkspaceRole.OWNER
    assert context.can_write is True


@pytest.mark.asyncio
async def test_header_is_required_for_multiple_memberships() -> None:
    user, first, first_membership = entities()
    second = Workspace(
        id=uuid7(),
        name="Shared",
        kind="shared",
        personal_owner_user_id=None,
    )
    second_membership = Membership(
        workspace_id=second.id,
        user_id=user.id,
        role="viewer",
    )
    dependency = make_get_current_workspace(config())

    with pytest.raises(HTTPException) as required:
        await dependency(
            make_request(),
            user=user,
            db=FakeSession(
                FakeResult(
                    rows=[(first, first_membership), (second, second_membership)]
                )
            ),
        )

    assert required.value.status_code == 400
    assert required.value.detail["code"] == "workspace_required"


@pytest.mark.asyncio
async def test_explicit_header_is_parsed_and_membership_scoped() -> None:
    user, workspace, membership = entities(role="editor")
    dependency = make_get_current_workspace(config())
    db = FakeSession(FakeResult(row=(workspace, membership)))

    context = await dependency(
        make_request({"X-Workspace-ID": str(workspace.id)}),
        user=user,
        db=db,
    )

    assert context.id == workspace.id
    assert context.role is WorkspaceRole.EDITOR
    compiled = str(db.statements[0].compile(compile_kwargs={"literal_binds": True}))
    assert workspace.id.hex in compiled
    assert "workspace_memberships.user_id = 1" in compiled

    with pytest.raises(HTTPException) as invalid:
        await dependency(
            make_request({"X-Workspace-ID": "not-a-uuid"}),
            user=user,
            db=FakeSession(),
        )
    assert invalid.value.status_code == 400
    assert invalid.value.detail["code"] == "workspace_id_invalid"

    with pytest.raises(HTTPException) as hidden:
        await dependency(
            make_request({"X-Workspace-ID": str(uuid7())}),
            user=user,
            db=FakeSession(FakeResult(row=None)),
        )
    assert hidden.value.status_code == 404
    assert hidden.value.detail["code"] == "workspace_not_found"


@pytest.mark.asyncio
async def test_api_token_scope_selects_workspace_and_rejects_mismatch() -> None:
    user, workspace, membership = entities()
    dependency = make_get_current_workspace(config())
    request = make_request()
    token = SimpleNamespace(workspace_id=workspace.id)
    set_request_auth_context(
        request,
        kind="api_token",
        user=user,
        api_token=token,
    )

    context = await dependency(
        request,
        user=user,
        db=FakeSession(FakeResult(row=(workspace, membership))),
    )
    assert context.id == workspace.id
    assert context.auth is not None and context.auth.api_token is token

    mismatch_request = make_request({"X-Workspace-ID": str(uuid7())})
    set_request_auth_context(
        mismatch_request,
        kind="api_token",
        user=user,
        api_token=token,
    )
    with pytest.raises(HTTPException) as mismatch:
        await dependency(mismatch_request, user=user, db=FakeSession())
    assert mismatch.value.status_code == 403
    assert mismatch.value.detail["code"] == "workspace_mismatch"


@pytest.mark.asyncio
async def test_workspace_role_dependency_allows_editor_but_denies_viewer() -> None:
    user, workspace, editor_membership = entities(role="editor")
    editor = WorkspaceContext(workspace, editor_membership, user)
    require_write = make_require_workspace_roles(
        unused_dependency,
        WorkspaceRole.OWNER,
        WorkspaceRole.EDITOR,
    )
    assert await require_write(context=editor) is editor

    viewer_membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role="viewer",
    )
    viewer = WorkspaceContext(workspace, viewer_membership, user)
    with pytest.raises(HTTPException) as read_only:
        await require_write(context=viewer)
    assert read_only.value.status_code == 403
    assert read_only.value.detail["code"] == "workspace_read_only"


@pytest.mark.asyncio
async def test_me_payload_prefers_personal_workspace_as_default() -> None:
    user, personal, personal_membership = entities()
    shared = Workspace(
        id=uuid7(),
        name="Shared",
        kind="shared",
        personal_owner_user_id=None,
    )
    shared_membership = Membership(
        workspace_id=shared.id,
        user_id=user.id,
        role="owner",
    )
    db = FakeSession(
        FakeResult(rows=[(shared, shared_membership), (personal, personal_membership)])
    )

    payload = await workspace_me_payload(db, Workspace, Membership, user)

    assert payload["default_workspace_id"] == str(personal.id)
    assert [entry["id"] for entry in payload["workspaces"]] == [
        str(shared.id),
        str(personal.id),
    ]
    assert payload["workspaces"][0]["role"] == "owner"

    user.default_workspace_id = shared.id
    explicit_db = FakeSession(
        FakeResult(rows=[(shared, shared_membership), (personal, personal_membership)])
    )
    explicit_payload = await workspace_me_payload(
        explicit_db,
        Workspace,
        Membership,
        user,
    )
    assert explicit_payload["default_workspace_id"] == str(shared.id)


@pytest.mark.asyncio
async def test_personal_workspace_provisioner_is_idempotent() -> None:
    user = User(id=7)
    user.default_workspace_id = None
    provision = make_personal_workspace_provisioner(Workspace, Membership)
    create_db = FakeSession(FakeResult(scalar=None), FakeResult(scalar=None))

    workspace = await provision(user, create_db)

    assert workspace.personal_owner_user_id == user.id
    assert workspace.kind == "personal"
    assert workspace.id.version == 7
    assert user.default_workspace_id == workspace.id
    assert create_db.flush_calls == 1
    membership = next(value for value in create_db.added if isinstance(value, Membership))
    assert membership.workspace_id == workspace.id
    assert membership.user_id == user.id
    assert membership.role == "owner"

    existing_membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role="viewer",
    )
    existing_db = FakeSession(
        FakeResult(scalar=workspace),
        FakeResult(scalar=existing_membership),
    )
    user.default_workspace_id = uuid7()
    assert await provision(user, existing_db) is workspace
    assert existing_membership.role == "owner"
    assert user.default_workspace_id == workspace.id
    assert existing_db.added == []


@pytest.mark.asyncio
async def test_a_new_personal_workspace_is_named_after_its_owner() -> None:
    # Misaka (item 20): every workspace was "Personal", so a switcher shared
    # with others could not tell them apart.
    user = User(id=8)
    user.username = "asuka"
    user.default_workspace_id = None
    provision = make_personal_workspace_provisioner(Workspace, Membership)
    workspace = await provision(user, FakeSession(FakeResult(scalar=None), FakeResult(scalar=None)))
    assert workspace.name == "asuka's home"

    named = User(id=9)
    named.username = "rei"
    named.display_name = "Rei Ayanami"
    named.default_workspace_id = None
    shown = await provision(named, FakeSession(FakeResult(scalar=None), FakeResult(scalar=None)))
    assert shown.name == "Rei Ayanami's home"

    long = User(id=10)
    long.username = "x" * 200
    long.default_workspace_id = None
    cut = await provision(long, FakeSession(FakeResult(scalar=None), FakeResult(scalar=None)))
    assert len(cut.name) == 128 and cut.name.endswith("'s home")

    nameless = User(id=13)
    nameless.username = "  "
    nameless.default_workspace_id = None
    unnamed = await provision(nameless, FakeSession(FakeResult(scalar=None), FakeResult(scalar=None)))
    assert unnamed.name == "My home"

    own = make_personal_workspace_provisioner(Workspace, Membership, name_fn=lambda _u: "Home")
    other = User(id=11)
    other.username = "misaka"
    other.default_workspace_id = None
    assert (await own(other, FakeSession(FakeResult(scalar=None), FakeResult(scalar=None)))).name == "Home"


@pytest.mark.asyncio
async def test_an_existing_personal_workspace_keeps_its_name() -> None:
    user = User(id=12)
    user.username = "asuka"
    user.default_workspace_id = None
    provision = make_personal_workspace_provisioner(Workspace, Membership)
    # Neither the first default ("Personal") nor the one before "<name>'s
    # home" ("asuka's workspace") is renamed: only new workspaces change.
    for old_name in ("Personal", "asuka's workspace"):
        existing = Workspace(name=old_name, kind="personal", personal_owner_user_id=user.id)
        membership = Membership(workspace_id=existing.id, user_id=user.id, role="owner")
        same = await provision(user, FakeSession(FakeResult(scalar=existing), FakeResult(scalar=membership)))
        assert same is existing
        assert same.name == old_name
