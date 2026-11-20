"""PostgreSQL proof that a tampered unsigned cursor answers 400.

PostgreSQL refuses every case of ``test_cursor_tampering.py`` at the driver
(int out of range, NUL, invalid byte sequence, timestamp out of range), so
this is where the 500s were. Skipped unless
INATOR_BACKEND_KIT_TEST_POSTGRES_URL names a postgresql+asyncpg URL whose
role may CREATE DATABASE; in CI the ``postgres-release-gate`` job sets it and
fails if the test is skipped.
"""

from __future__ import annotations

import os

import pytest

from test_cursor_tampering import (
    assert_an_int32_codec_refuses_what_an_integer_column_cannot_bind,
    assert_tampered_cursors_answer_400,
)
from test_storable_text_postgres import scratch_database

POSTGRES_URL = os.environ.get("INATOR_BACKEND_KIT_TEST_POSTGRES_URL", "")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="INATOR_BACKEND_KIT_TEST_POSTGRES_URL is not set",
)


@pytest.mark.asyncio
async def test_tampered_cursors_answer_400_on_postgresql() -> None:
    async with scratch_database() as url:
        await assert_tampered_cursors_answer_400(url)


@pytest.mark.asyncio
async def test_an_int_past_an_integer_column_answers_400_on_postgresql() -> None:
    async with scratch_database() as url:
        await assert_an_int32_codec_refuses_what_an_integer_column_cannot_bind(url)
