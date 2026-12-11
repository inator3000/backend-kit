"""An API token acts in the workspace its creator chose.

``POST /tokens`` takes ``workspaceId``: the caller must be a member of that
workspace with a role the application's workspace dependency accepts, and a
workspace they are not in answers exactly like one that does not exist.
Without it the token acts in the current workspace, as before. With
``every_workspace`` the list and revoke reach the caller's tokens in every
workspace they still belong to. Whichever workspace a token was minted for,
it acts only there.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import DateTime, String, delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from inator_backend_kit import (
    INCLUDE_ALL_WORKSPACES_OPTION,
    CreatedAtMixin,
    SecurityConfig,
    TokensConfig,
    UUIDv7AuthUserMixin,
    UUIDv7PrimaryKeyMixin,
    UUIDv7WorkspaceMembershipMixin,
    WorkspaceConfig,
    WorkspaceContext,
    WorkspaceMixin,
    WorkspaceOwnedMixin,
    create_backend_dependencies,
    hash_token,
    create_tokens_router,
    install_dependency_error_responses,
    install_workspace_statement_scope,
    make_get_current_workspace,
    make_require_workspace_roles,
    remove_workspace_statement_scope,
    uuid7,
    uuid7_foreign_key,
)
from inator_backend_kit.audit import WORKSPACE_ID_INFO_KEY
from inator_backend_kit.security import make_access_token


class Base(DeclarativeBase):
    pass


class User(UUIDv7AuthUserMixin, Base):
    __tablename__ = "users"


class Workspace(WorkspaceMixin, Base):
    __tablename__ = "workspaces"


class Membership(UUIDv7WorkspaceMembershipMixin, Base):
    __tablename__ = "workspace_memberships"


# Workspace-owned, so the statement scope narrows it in a bound session.
class ApiToken(UUIDv7PrimaryKeyMixin, CreatedAtMixin, WorkspaceOwnedMixin, Base):
    __tablename__ = "api_tokens"

    user_id: Mapped[UUID] = uuid7_foreign_key("users.id", ondelete="CASCADE")
    name: Mapped[str] = mapped_column(String(128))
    prefix: Mapped[str] = mapped_column(String(8))
    last4: Mapped[str] = mapped_column(String(8))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


pytestmark = pytest.mark.asyncio

SECURITY = SecurityConfig(secret="test-secret-that-is-at-least-32-bytes")
HOME, SHARED, READ_ONLY, FOREIGN = uuid7(), uuid7(), uuid7(), uuid7()


@dataclass
class Api:
    client: AsyncClient
    # Plain sessions, for what the test itself writes and reads.
    sessions: async_sessionmaker
    jwt: dict[str, str]
    user_id: UUID

    async def seed_token(self, workspace_id: UUID) -> str:
        async with self.sessions() as db:
            token = ApiToken(
                user_id=self.user_id,
                workspace_id=workspace_id,
                name="cli",
                prefix="test_",
                last4="0000",
                token_hash=hash_token(f"test_{workspace_id}"),
            )
            db.add(token)
            await db.commit()
            return str(token.id)

    async def tokens_in_database(self) -> int:
        async with self.sessions() as db:
            return await db.scalar(
                select(func.count())
                .select_from(ApiToken)
                .execution_options(**{INCLUDE_ALL_WORKSPACES_OPTION: True})
            )

    async def leave(self, workspace_id: UUID) -> None:
        async with self.sessions() as db:
            await db.execute(
                delete(Membership).where(Membership.workspace_id == workspace_id)
            )
            await db.commit()

    async def mint(self, header: UUID | None, **body: Any):
        headers = dict(self.jwt)
        if header is not None:
            headers["X-Workspace-ID"] = str(header)
        return await self.client.post(
            "/tokens", json={"name": "cli", **body}, headers=headers
        )


async def _api(
    tmp_path: Path,
    *,
    viewers_mint: bool = True,
    every_workspace: bool = False,
    session_class: type[Session] = Session,
    session_info: dict[str, Any] | None = None,
    memberships: tuple[tuple[UUID, str], ...] = (
        (HOME, "owner"),
        (SHARED, "editor"),
        (READ_ONLY, "viewer"),
    ),
) -> AsyncIterator[Api]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'tokens.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        seed = async_sessionmaker(engine, expire_on_commit=False)
        async with seed() as db:
            user = User(username="casey", password_hash="x")
            stranger = User(username="mari", password_hash="x")
            db.add_all([user, stranger])
            db.add_all(
                Workspace(id=workspace_id, name=f"w{index}")
                for index, workspace_id in enumerate((HOME, SHARED, READ_ONLY, FOREIGN))
            )
            await db.flush()
            db.add_all(
                Membership(workspace_id=workspace_id, user_id=user.id, role=role)
                for workspace_id, role in memberships
            )
            db.add(Membership(workspace_id=FOREIGN, user_id=stranger.id, role="owner"))
            await db.commit()
            user_id = user.id

        sessions = async_sessionmaker(
            engine,
            expire_on_commit=False,
            sync_session_class=session_class,
            info=session_info or {},
        )
        deps = create_backend_dependencies(
            user_model=User,
            token_model=ApiToken,
            session_factory=sessions,
            security=SECURITY,
        )
        common = dict(
            workspace_model=Workspace, membership_model=Membership, get_db=deps.get_db
        )
        get_jwt_workspace = make_get_current_workspace(
            WorkspaceConfig(**common, get_current_user=deps.get_jwt_user)
        )
        get_current_workspace = make_get_current_workspace(
            WorkspaceConfig(**common, get_current_user=deps.get_current_user)
        )
        app = FastAPI()
        app.include_router(
            create_tokens_router(
                TokensConfig(
                    token_model=ApiToken,
                    get_db=deps.get_db,
                    get_current_user=deps.get_jwt_user,
                    get_current_workspace=(
                        get_jwt_workspace
                        if viewers_mint
                        else make_require_workspace_roles(
                            get_jwt_workspace, "owner", "editor"
                        )
                    ),
                    prefix="test_",
                    every_workspace=every_workspace,
                )
            )
        )

        @app.get("/acts-in")
        async def acts_in(
            workspace: WorkspaceContext = Depends(get_current_workspace),
        ) -> dict[str, str]:
            return {"workspace_id": str(workspace.id)}

        install_dependency_error_responses(app)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://api.test"
        ) as client:
            yield Api(
                client=client,
                sessions=seed,
                jwt={"Authorization": f"Bearer {make_access_token(SECURITY, user_id)}"},
                user_id=user_id,
            )
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def api(tmp_path: Path) -> AsyncIterator[Api]:
    async for one in _api(tmp_path):
        yield one


async def test_a_token_minted_for_another_workspace_acts_only_there(api: Api) -> None:
    minted = await api.mint(HOME, workspaceId=str(SHARED))
    assert minted.status_code == 200, minted.text
    assert minted.json()["workspace_id"] == str(SHARED)

    token = {"X-API-Token": minted.json()["plaintext"]}
    alone = await api.client.get("/acts-in", headers=token)
    assert alone.json() == {"workspace_id": str(SHARED)}
    elsewhere = await api.client.get(
        "/acts-in", headers={**token, "X-Workspace-ID": str(HOME)}
    )
    assert elsewhere.status_code == 403
    assert elsewhere.json()["detail"]["code"] == "workspace_mismatch"


async def test_the_body_spelling_workspace_id_is_accepted_too(api: Api) -> None:
    minted = await api.mint(HOME, workspace_id=str(SHARED))
    assert minted.status_code == 200, minted.text
    assert minted.json()["workspace_id"] == str(SHARED)


async def test_a_chosen_workspace_needs_no_header(api: Api) -> None:
    # Three memberships and no X-Workspace-ID: the body is enough.
    minted = await api.mint(None, workspaceId=str(SHARED))
    assert minted.status_code == 200, minted.text
    assert minted.json()["workspace_id"] == str(SHARED)


async def test_a_workspace_the_caller_is_not_in_answers_like_a_missing_one(
    api: Api,
) -> None:
    foreign = await api.mint(HOME, workspaceId=str(FOREIGN))
    missing = await api.mint(HOME, workspaceId=str(uuid7()))

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()
    assert foreign.json()["detail"]["code"] == "workspace_not_found"
    assert await api.tokens_in_database() == 0


async def test_a_workspace_the_caller_left_is_refused(api: Api) -> None:
    await api.leave(SHARED)
    refused = await api.mint(HOME, workspaceId=str(SHARED))
    assert refused.status_code == 404
    assert refused.json()["detail"]["code"] == "workspace_not_found"


async def test_a_viewer_is_refused_where_viewers_cannot_mint(tmp_path: Path) -> None:
    async for api in _api(tmp_path, viewers_mint=False):
        refused = await api.mint(HOME, workspaceId=str(READ_ONLY))
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "workspace_read_only"
        # The header naming the viewer's workspace is refused the same way.
        assert (await api.mint(READ_ONLY)).status_code == 403
        assert await api.tokens_in_database() == 0

        allowed = await api.mint(READ_ONLY, workspaceId=str(SHARED))
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["workspace_id"] == str(SHARED)


async def test_a_viewer_mints_where_the_application_lets_viewers_mint(
    api: Api,
) -> None:
    minted = await api.mint(HOME, workspaceId=str(READ_ONLY))
    assert minted.status_code == 200, minted.text
    assert minted.json()["workspace_id"] == str(READ_ONLY)


async def test_without_a_choice_the_token_acts_in_the_current_workspace(
    tmp_path: Path, api: Api
) -> None:
    current = await api.mint(SHARED)
    assert current.status_code == 200, current.text
    assert current.json()["workspace_id"] == str(SHARED)
    # Several workspaces and no header: still the current-workspace rule.
    unnamed = await api.mint(None)
    assert unnamed.status_code == 400
    assert unnamed.json()["detail"]["code"] == "workspace_required"


async def test_a_single_membership_needs_neither_header_nor_choice(
    tmp_path: Path,
) -> None:
    async for api in _api(tmp_path, memberships=((HOME, "owner"),)):
        minted = await api.mint(None)
        assert minted.status_code == 200, minted.text
        assert minted.json()["workspace_id"] == str(HOME)


async def _mint_in(api: Api, *workspaces: UUID) -> dict[UUID, str]:
    ids = {}
    for workspace_id in workspaces:
        minted = await api.mint(HOME, workspaceId=str(workspace_id))
        assert minted.status_code == 200, minted.text
        ids[workspace_id] = minted.json()["id"]
    return ids


async def test_the_list_stays_in_the_current_workspace_by_default(api: Api) -> None:
    ids = await _mint_in(api, HOME, SHARED)
    listed = await api.client.get(
        "/tokens", headers={**api.jwt, "X-Workspace-ID": str(HOME)}
    )
    assert [one["id"] for one in listed.json()] == [ids[HOME]]
    # ...and so does revoke: the shared workspace's token is not found here.
    revoked = await api.client.delete(
        f"/tokens/{ids[SHARED]}", headers={**api.jwt, "X-Workspace-ID": str(HOME)}
    )
    assert revoked.status_code == 404
    assert await api.tokens_in_database() == 2


class ScopedSession(Session):
    pass


@pytest.fixture
def scoped_session() -> Any:
    listener = install_workspace_statement_scope(ScopedSession, models=Base)
    try:
        yield ScopedSession
    finally:
        remove_workspace_statement_scope(listener, ScopedSession)


@pytest.mark.parametrize("bound", [False, True], ids=["unbound", "bound-to-home"])
async def test_every_workspace_lists_and_revokes_tokens_of_each_membership(
    tmp_path: Path, scoped_session: type[Session], bound: bool
) -> None:
    # An application may bind each request session to one workspace; the
    # list and revoke name none, so that binding must not narrow them.
    async for api in _api(
        tmp_path,
        every_workspace=True,
        session_class=scoped_session,
        session_info={WORKSPACE_ID_INFO_KEY: HOME} if bound else None,
    ):
        ids = {
            workspace_id: await api.seed_token(workspace_id)
            for workspace_id in (HOME, SHARED, READ_ONLY)
        }

        listed = await api.client.get("/tokens", headers=api.jwt)
        assert listed.status_code == 200, listed.text
        assert {one["id"]: one["workspace_id"] for one in listed.json()} == {
            ids[workspace_id]: str(workspace_id) for workspace_id in ids
        }

        # A workspace the caller left: its token is neither listed nor
        # revocable, though the application kept the row.
        await api.leave(READ_ONLY)
        listed = await api.client.get("/tokens", headers=api.jwt)
        assert {one["id"] for one in listed.json()} == {ids[HOME], ids[SHARED]}
        gone = await api.client.delete(f"/tokens/{ids[READ_ONLY]}", headers=api.jwt)
        assert gone.status_code == 404

        # Revoking a token of another workspace than the current one.
        revoked = await api.client.delete(
            f"/tokens/{ids[SHARED]}",
            headers={**api.jwt, "X-Workspace-ID": str(HOME)},
        )
        assert revoked.status_code == 200, revoked.text
        listed = await api.client.get("/tokens", headers=api.jwt)
        assert [one["id"] for one in listed.json()] == [ids[HOME]]
        assert await api.tokens_in_database() == 2


async def _hand_made_workspace() -> None:
    return None


def _router(get_current_workspace: Any, **options: Any) -> Any:
    return create_tokens_router(
        TokensConfig(
            token_model=ApiToken,
            get_db=lambda: None,
            get_current_user=lambda: None,
            get_current_workspace=get_current_workspace,
            **options,
        )
    )


@pytest.mark.parametrize(
    "dependency",
    [
        _hand_made_workspace,
        # A role gate over a hand-written dependency (dashinator3000's and
        # netruninator3000's shape): the gate alone cannot say the rule.
        make_require_workspace_roles(_hand_made_workspace, "owner", "editor"),
    ],
    ids=["hand-written", "roles-over-hand-written"],
)
async def test_a_dependency_not_built_by_the_kit_all_the_way_down_keeps_the_old_router(
    dependency: Any,
) -> None:
    app = FastAPI()
    app.include_router(_router(dependency))
    create = app.openapi()["paths"]["/tokens"]["post"]
    body_ref = create["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    body = app.openapi()["components"]["schemas"][body_ref.rsplit("/", 1)[1]]
    assert "workspaceId" not in body["properties"]

    with pytest.raises(ValueError, match="innermost dependency"):
        _router(dependency, every_workspace=True)


async def test_every_workspace_checks_membership_not_the_minting_role(
    tmp_path: Path,
) -> None:
    # A viewer where viewers may not mint still sees, and can revoke, the
    # token they minted there while they were an editor.
    async for api in _api(tmp_path, viewers_mint=False, every_workspace=True):
        kept = await api.seed_token(READ_ONLY)
        listed = await api.client.get("/tokens", headers=api.jwt)
        assert [one["id"] for one in listed.json()] == [kept]
        revoked = await api.client.delete(f"/tokens/{kept}", headers=api.jwt)
        assert revoked.status_code == 200, revoked.text
        assert await api.tokens_in_database() == 0


async def test_the_openapi_document_offers_the_choice_and_its_refusals(
    api: Api,
) -> None:
    document = (await api.client.get("/openapi.json")).json()
    create = document["paths"]["/tokens"]["post"]
    body_ref = create["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    body = document["components"]["schemas"][body_ref.rsplit("/", 1)[1]]
    assert "workspaceId" in body["properties"]
    assert "workspaceId" not in body.get("required", [])
    assert "X-Workspace-ID" in {one["name"] for one in create["parameters"]}
    assert {"400", "403", "404"} <= set(create["responses"])
