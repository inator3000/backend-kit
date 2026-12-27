"""PostgreSQL proof that a refused row's values stay out of the server log.

``hide_parameters`` hides a statement's values, but PostgreSQL repeats the row
in the error's ``DETAIL``, and an unhandled error is logged with its whole
chain. Skipped unless INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a
postgresql+asyncpg URL; the CI ``postgres-release-gate`` job fails if it is
skipped.
"""

from __future__ import annotations

import os
import traceback

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from inator_backend_kit import (
    EngineConfig,
    create_async_session_bundle,
    is_unique_violation,
)

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = [
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
    ),
    pytest.mark.asyncio,
]

TABLES = (
    "CREATE TEMP TABLE lists (id int PRIMARY KEY) ON COMMIT DROP",
    "CREATE TEMP TABLE notes (title text NOT NULL CONSTRAINT one_title UNIQUE,"
    " body text NOT NULL, list_id int CONSTRAINT in_a_list REFERENCES lists)"
    " ON COMMIT DROP",
    "INSERT INTO notes VALUES ('Biopsy result', 'from the clinic', NULL)",
)
INSERT = text("INSERT INTO notes VALUES (:title, :body, :list_id)")


async def _refused(row: dict[str, object], config: EngineConfig | None = None):
    bundle = create_async_session_bundle(POSTGRES_URL, config=config)
    try:
        async with bundle.session_factory() as session:
            for statement in TABLES:
                await session.execute(text(statement))
            with pytest.raises(IntegrityError) as failure:
                await session.execute(INSERT, row)
        return failure.value
    finally:
        await bundle.dispose()


def _logged(error: BaseException) -> str:
    """What a server logs for an error nobody handled."""

    return "".join(traceback.format_exception(error))


@pytest.mark.parametrize(
    ("row", "named"),
    [
        ({"title": "Clinic visit", "body": None, "list_id": None}, '"body"'),
        ({"title": "Biopsy result", "body": "clinic", "list_id": None}, "one_title"),
        ({"title": "Clinic visit", "body": "clinic", "list_id": 4711}, "in_a_list"),
    ],
    ids=["missing value", "duplicate", "missing parent"],
)
async def test_the_log_of_a_refused_row_names_the_rule_and_not_the_values(
    row: dict[str, object], named: str
) -> None:
    error = await _refused(row)
    logged = _logged(error)
    for value in ("Biopsy", "linic", "4711"):
        assert value not in logged
    assert named in logged
    assert is_unique_violation(error) is (named == "one_title")


async def test_an_application_that_shows_parameters_sees_the_row() -> None:
    error = await _refused(
        {"title": "Clinic visit", "body": None, "list_id": None},
        EngineConfig(hide_parameters=False),
    )
    assert "Failing row contains (Clinic visit, null, null)" in _logged(error)
