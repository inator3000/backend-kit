"""Stored-file downloads: streamed in chunks from the opened file, the cache
policy the caller names, a 304 for a matching ETag, the file always closed."""

from __future__ import annotations

from enum import StrEnum
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from inator_backend_kit import DiskSpaceGuard
from inator_backend_kit.file_responses import (
    FileCache,
    content_disposition,
    file_etag,
    stored_file_response,
)
from inator_backend_kit.file_storage import DiskFileStore


class Variant(StrEnum):
    ORIGINAL = "orig"


def _store(tmp_path) -> DiskFileStore[Variant]:
    stats = SimpleNamespace(f_bavail=10**12, f_frsize=1)
    guard = DiskSpaceGuard(tmp_path, 0, statvfs=lambda _path: stats)
    return DiskFileStore(tmp_path / "files", guard, variants=Variant)


class _CountingHandle:
    """Wraps the opened file to see how it is read and that it is closed."""

    def __init__(self, handle) -> None:
        self._handle = handle
        self.reads: list[int] = []
        self.closed = False

    def read(self, size: int = -1) -> bytes:
        self.reads.append(size)
        return self._handle.read(size)

    def close(self) -> None:
        self.closed = True
        self._handle.close()


def _app(store, opened: list, *, cache: FileCache, etag: str | None, chunk_bytes: int = 4):
    app = FastAPI()
    workspace_id, file_id = uuid4(), uuid4()

    @app.get("/file")
    async def download(request: Request):
        stored = store.open(workspace_id, file_id, Variant.ORIGINAL)
        stored.handle = _CountingHandle(stored.handle)
        opened.append(stored.handle)
        return stored_file_response(
            stored,
            request=request,
            media_type="application/pdf",
            file_name="Квитанція 1.pdf",
            disposition="attachment",
            cache=cache,
            etag=etag,
            chunk_bytes=chunk_bytes,
        )

    return app, workspace_id, file_id


async def _get(app, headers=None) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get("/file", headers=headers)


@pytest.mark.asyncio
async def test_a_download_streams_the_file_in_chunks_and_closes_it(tmp_path) -> None:
    store = _store(tmp_path)
    opened: list[_CountingHandle] = []
    app, workspace_id, file_id = _app(store, opened, cache=FileCache.NO_STORE, etag=None)
    store.write(workspace_id, file_id, {Variant.ORIGINAL: b"0123456789"})

    response = await _get(app)

    assert response.status_code == 200
    assert response.content == b"0123456789"
    assert response.headers["content-length"] == "10"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"_________ 1.pdf\"; "
        "filename*=UTF-8''%D0%9A%D0%B2%D0%B8%D1%82%D0%B0%D0%BD%D1%86%D1%96%D1%8F%201.pdf"
    )
    assert "etag" not in response.headers
    # Never one read of the whole object: 4-byte chunks until the end.
    assert opened[0].reads and set(opened[0].reads) == {4}
    assert opened[0].closed


@pytest.mark.asyncio
async def test_an_immutable_variant_carries_its_etag_and_a_match_is_a_bodyless_304(tmp_path) -> None:
    store = _store(tmp_path)
    opened: list[_CountingHandle] = []
    etag = file_etag("a" * 64, "orig")
    app, workspace_id, file_id = _app(store, opened, cache=FileCache.IMMUTABLE, etag=etag)
    store.write(workspace_id, file_id, {Variant.ORIGINAL: b"photo bytes"})

    first = await _get(app)
    assert first.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert first.headers["etag"] == etag

    again = await _get(app, {"If-None-Match": f'"other", W/{etag}'})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag
    assert again.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert opened[1].reads == []
    assert opened[1].closed

    stale = await _get(app, {"If-None-Match": '"other"'})
    assert stale.status_code == 200
    assert stale.content == b"photo bytes"


def test_the_etag_changes_with_anything_that_shapes_the_response() -> None:
    base = file_etag("a" * 64, "orig", "photo.jpg")
    assert base.startswith('"') and base.endswith('"')
    assert file_etag("a" * 64, "orig", "photo.jpg") == base
    assert file_etag("a" * 64, "thumb", "photo.jpg") != base
    assert file_etag("a" * 64, "orig", "renamed.jpg") != base
    assert file_etag("b" * 64, "orig", "photo.jpg") != base
    # Parts are separated: moving a character across the boundary is another tag.
    assert file_etag("ab", "c") != file_etag("a", "bc")


def test_a_name_without_ascii_still_has_a_fallback() -> None:
    assert content_disposition("inline", "фото.jpg").startswith('inline; filename="____.jpg";')
    assert content_disposition("inline", "\"").startswith('inline; filename="_";')
    assert content_disposition("inline", "   ").startswith('inline; filename="file";')
