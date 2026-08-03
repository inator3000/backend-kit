from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from examples.canonical_app.app.main import app
from examples.canonical_app.app.transport.dependencies import NOTE_STORE
from inator_backend_kit.architecture_testing import (
    ImportBoundaryPolicy,
    ImportCyclePolicy,
    RouteAdapterPolicy,
    TransactionBoundary,
    assert_no_architecture_violations,
    find_import_boundary_violations,
    find_import_cycle_violations,
    find_route_adapter_violations,
    find_transaction_boundaries,
    find_transaction_boundary_violations,
)


EXAMPLE_APP = Path(__file__).parents[1] / "examples/canonical_app/app"


@pytest.mark.asyncio
async def test_canonical_app_command_and_error_contract_end_to_end() -> None:
    NOTE_STORE.clear()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        created = await client.post("/api/notes", json={"title": "Roadmap"})
        conflict = await client.post("/api/notes", json={"title": "Roadmap"})
        invalid = await client.post(
            "/api/notes",
            json={"title": "Another", "unexpected": True},
        )

    assert created.status_code == 200
    assert created.json()["title"] == "Roadmap"
    assert conflict.status_code == 409
    assert conflict.json() == {
        "detail": {
            "code": "note.title_conflict",
            "message": "A note with this title already exists",
            "params": {"title": "Roadmap"},
        }
    }
    assert invalid.status_code == 422


def test_canonical_app_satisfies_shared_architecture_ratchets() -> None:
    pure_policy = ImportBoundaryPolicy(
        package="examples.canonical_app.app.application",
        forbidden_prefixes=(
            "fastapi",
            "starlette",
            "examples.canonical_app.app.transport",
            "examples.canonical_app.app.infrastructure",
        ),
        allowed_application_prefixes=(
            "examples.canonical_app.app.application",
            "examples.canonical_app.app.contracts",
            "examples.canonical_app.app.domain",
            "examples.canonical_app.app.ports",
        ),
    )
    assert_no_architecture_violations(
        find_import_boundary_violations(
            EXAMPLE_APP / "application",
            policy=pure_policy,
        )
    )
    assert_no_architecture_violations(
        find_route_adapter_violations(
            EXAMPLE_APP / "transport/http/notes.py",
            policy=RouteAdapterPolicy(
                package="examples.canonical_app.app.transport.http",
                delegate_prefixes=("examples.canonical_app.app.application",),
            ),
        )
    )
    assert find_transaction_boundaries(EXAMPLE_APP) == (
        TransactionBoundary(
            "application/notes.py",
            32,
            14,
            "create_note",
            "uow",
            "commit",
        ),
        TransactionBoundary(
            "infrastructure/notes.py",
            51,
            18,
            "InMemoryNoteUnitOfWork.__aexit__",
            "self",
            "rollback",
        ),
    )
    assert_no_architecture_violations(
        find_transaction_boundary_violations(
            EXAMPLE_APP,
            allowed_relative_globs=("infrastructure/notes.py",),
            allowed_function_globs=("application/notes.py:create_note",),
        )
    )
    assert_no_architecture_violations(
        find_import_cycle_violations(
            EXAMPLE_APP,
            policy=ImportCyclePolicy(
                package="examples.canonical_app.app",
                include_prefixes=(
                    "examples.canonical_app.app.application",
                    "examples.canonical_app.app.domain",
                    "examples.canonical_app.app.ports",
                ),
            ),
        )
    )
