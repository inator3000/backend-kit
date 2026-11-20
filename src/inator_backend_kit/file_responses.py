"""Downloads of stored files: streamed from the opened file, with a cache policy.

``stored_file_response`` sends a :class:`~inator_backend_kit.file_storage.StoredObject`
in chunks read off the event loop, so a download costs one chunk of memory,
not the whole object, and the file it sends is the one ``DiskFileStore.open``
checked (no symlink followed, no second lookup by path).

Every response carries ``X-Content-Type-Options: nosniff``, a sandboxing CSP
and ``Content-Disposition`` with an ASCII fallback and the UTF-8 name. The
cache policy is the caller's, by what the URL names:

- ``FileCache.IMMUTABLE``: the bytes behind this URL never change (a variant
  addressed by its file id: an uploaded photo, its thumbnail). The browser
  keeps it for a year without asking again.
- ``FileCache.REVALIDATE``: may be cached, but asked about on every use; with
  an ``ETag`` the answer is a body-less 304.
- ``FileCache.NO_STORE``: never kept (a document whose deletion, or the
  reader's removal from the workspace, must take effect at once on a shared
  device).

All three are ``private``: a download is answered for one signed-in caller.
With an ``etag`` (``file_etag`` of the stored digest, e.g. the upload's
sha256, and whatever else shapes the response), a request whose
``If-None-Match`` names it gets a 304 and the file is closed unread.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum
from urllib.parse import quote

import anyio
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.types import Receive, Scope, Send

from .file_storage import StoredObject

CHUNK_BYTES = 64 * 1024

SANDBOX_CSP = "default-src 'none'; sandbox"


class FileCache(StrEnum):
    """``Cache-Control`` for a download, by whether its bytes can change."""

    IMMUTABLE = "private, max-age=31536000, immutable"
    REVALIDATE = "private, no-cache"
    NO_STORE = "private, no-store"


def content_disposition(disposition: str, name: str) -> str:
    """``inline``/``attachment`` with an ASCII fallback and the UTF-8 name (RFC 6266)."""

    fallback = (
        "".join(
            char if char.isascii() and (char.isalnum() or char in " ._-()") else "_"
            for char in name
        ).strip()
        or "file"
    )
    return f"{disposition}; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


def file_etag(*parts: str) -> str:
    """A strong, quoted ETag from the stored digest and what else shapes the
    response (variant, media type, file name, disposition)."""

    digest = hashlib.sha256()
    for part in parts:
        digest.update(part.encode("utf-8") + b"\x00")
    return f'"{digest.hexdigest()[:32]}"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Whether ``If-None-Match`` names this ETag (weak comparison, or ``*``)."""

    if not if_none_match:
        return False
    tags = [tag.strip() for tag in if_none_match.split(",")]
    return "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags)


class _StoredFileStream(StreamingResponse):
    """A streaming response that closes its stored file however it ends."""

    def __init__(self, stored: StoredObject, *, chunk_bytes: int, **kwargs) -> None:
        self._stored = stored
        self._chunk_bytes = chunk_bytes
        super().__init__(self._chunks(), **kwargs)

    async def _chunks(self):
        while chunk := await anyio.to_thread.run_sync(self._stored.handle.read, self._chunk_bytes):
            yield chunk

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stored.close()


def stored_file_response(
    stored: StoredObject,
    *,
    request: Request,
    media_type: str,
    file_name: str,
    cache: FileCache,
    disposition: str = "inline",
    etag: str | None = None,
    chunk_bytes: int = CHUNK_BYTES,
) -> Response:
    """Stream ``stored`` (which this response closes) with the download headers,
    or answer 304 when ``If-None-Match`` names ``etag``.

    ``disposition="inline"`` suits images. Send a PDF (or anything else a
    browser opens in a built-in viewer) as ``"attachment"``: the sandboxing
    CSP keeps the file's own content from running, and Chromium's PDF viewer
    does not open inside such a sandbox, so an inline PDF shows as blocked.
    """

    headers = {"Cache-Control": cache.value}
    if etag is not None:
        headers["ETag"] = etag
        if etag_matches(request.headers.get("if-none-match"), etag):
            stored.close()
            return Response(status_code=304, headers=headers)
    headers.update(
        {
            "Content-Length": str(stored.size),
            "Content-Disposition": content_disposition(disposition, file_name),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": SANDBOX_CSP,
        }
    )
    return _StoredFileStream(
        stored, chunk_bytes=chunk_bytes, media_type=media_type, headers=headers
    )


__all__ = [
    "CHUNK_BYTES",
    "SANDBOX_CSP",
    "FileCache",
    "content_disposition",
    "etag_matches",
    "file_etag",
    "stored_file_response",
]
