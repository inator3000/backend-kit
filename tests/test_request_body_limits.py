from __future__ import annotations

import asyncio
import dataclasses
import json
import tracemalloc
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import anyio
from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    UploadFile,
)
from fastapi.responses import StreamingResponse
import httpx
import pytest

from inator_backend_kit import request_body_limits as limits_module
from inator_backend_kit._body_memory import (
    SharePool,
    json_value_bound,
    parsed_json_bytes,
)
from inator_backend_kit.request_body_limits import (
    MiB,
    RequestBodyLimitMiddleware,
    RequestBodyLimits,
    install_request_body_limits,
    read_multipart_form,
    request_body_limit,
    stream_request_body,
)
from inator_backend_kit.testing import asgi_client
from starlette.types import Message, Receive, Scope, Send


CAP = 1024
CHUNK = 256


@dataclass
class Observed:
    """What reached the application behind the middleware."""

    received_messages: int = 0
    received_bytes: int = 0
    auth_calls: int = 0
    handler_calls: list[str] = field(default_factory=list)


class CountingApp:
    """Outermost wrapper counting what the server hands to the stack."""

    def __init__(self, app: FastAPI, observed: Observed) -> None:
        self.app = app
        self.observed = observed

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def counting_receive() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                self.observed.received_messages += 1
                self.observed.received_bytes += len(message.get("body", b""))
            return message

        await self.app(scope, counting_receive, send)


def _build(
    limits: RequestBodyLimits | None = None,
) -> tuple[CountingApp, Observed]:
    observed = Observed()
    app = FastAPI()

    async def require_auth(request: Request) -> None:
        observed.auth_calls += 1
        if request.headers.get("authorization") != "Bearer ok":
            raise HTTPException(status_code=401, detail="Not authenticated")

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        observed.handler_calls.append("echo")
        return {"bytes": len(await request.body())}

    @app.post("/slow-reader")
    async def slow_reader(request: Request) -> dict[str, int]:
        # Server-side work (a lock, a quota check) before the body is read.
        await asyncio.sleep(0.6)
        return {"bytes": len(await request.body())}

    @app.post("/per-chunk")
    async def per_chunk(request: Request) -> dict[str, int]:
        # Server-side work for every chunk, at whatever size the client picks.
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            await asyncio.sleep(0.005)
        return {"bytes": size}

    @app.post("/json")
    async def parse_json(payload: list[int]) -> dict[str, int]:
        observed.handler_calls.append("json")
        return {"items": len(payload)}

    @app.post("/private", dependencies=[Depends(require_auth)])
    async def private(payload: dict[str, Any]) -> dict[str, int]:
        observed.handler_calls.append("private")
        return {"keys": len(payload)}

    @app.post("/upload")
    @request_body_limit(8 * CAP)
    async def upload(request: Request) -> dict[str, int]:
        observed.handler_calls.append("upload")
        return {"bytes": len(await request.body())}

    @app.post("/files")
    @request_body_limit(8 * CAP)
    async def files(upload: UploadFile) -> dict[str, int]:
        return {"bytes": len(await upload.read())}

    imports = APIRouter(dependencies=[Depends(require_auth)])

    # The marker may also sit above the route decorator.
    @request_body_limit(4 * CAP)
    @imports.post("/archive")
    async def import_archive(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    @imports.post("/manifest")
    @request_body_limit(CAP // 2)
    async def import_manifest(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    app.include_router(imports, prefix="/imports")

    sub = FastAPI()

    @sub.post("/upload")
    @request_body_limit(8 * CAP)
    async def sub_upload(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    app.mount("/sub", sub)

    @app.post("/stream")
    async def stream(request: Request) -> StreamingResponse:
        await request.body()

        async def chunks() -> AsyncIterator[bytes]:
            for index in range(3):
                await asyncio.sleep(0.1)
                yield f"part-{index};".encode()

        return StreamingResponse(chunks(), media_type="text/plain")

    install_request_body_limits(
        app,
        limits or RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=None),
    )
    return CountingApp(app, observed), observed


def _client(app: CountingApp) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    )


class Offered:
    """A chunked request body that records how much of it was pulled."""

    def __init__(self, total: int, *, chunk: int = CHUNK) -> None:
        self.total = total
        self.chunk = chunk
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while self.pulled < self.total:
            size = min(self.chunk, self.total - self.pulled)
            self.pulled += size
            yield b"x" * size


def _too_large(max_bytes: int) -> dict[str, Any]:
    return {
        "detail": {
            "code": "request_body_too_large",
            "message": "Request body is too large",
            "params": {"max_bytes": max_bytes},
        }
    }


@pytest.mark.asyncio
async def test_declared_oversized_body_is_refused_before_the_app_reads_it() -> None:
    app, observed = _build()
    body = b"[" + b"1," * (CAP // 2) + b"1]"
    assert len(body) > CAP

    async with _client(app) as client:
        response = await client.post(
            "/json", content=body, headers={"Content-Type": "application/json"}
        )

    assert response.status_code == 413
    assert response.json() == _too_large(CAP)
    assert response.headers["connection"] == "close"
    assert observed.received_messages == 0
    assert observed.handler_calls == []


@pytest.mark.asyncio
async def test_chunked_oversized_body_is_stopped_at_the_cap() -> None:
    app, observed = _build()
    body = Offered(total=100 * CAP)

    async with _client(app) as client:
        response = await client.post("/echo", content=body)

    assert response.status_code == 413
    assert response.json() == _too_large(CAP)
    assert response.headers["connection"] == "close"
    assert body.pulled <= CAP + CHUNK
    assert observed.received_bytes <= CAP + CHUNK
    assert observed.handler_calls == ["echo"]


@pytest.mark.asyncio
async def test_bodies_up_to_the_cap_are_admitted_declared_or_chunked() -> None:
    app, _observed = _build()

    async with _client(app) as client:
        declared = await client.post("/echo", content=b"x" * CAP)
        chunked = await client.post("/echo", content=Offered(total=CAP))
        empty = await client.post("/echo")
        parsed = await client.post(
            "/json",
            content=b"[" + b"1," * (CAP // 2 - 2) + b"1]",
            headers={"Content-Type": "application/json"},
        )

    assert declared.status_code == 200
    assert declared.json() == {"bytes": CAP}
    assert chunked.status_code == 200
    assert chunked.json() == {"bytes": CAP}
    assert empty.json() == {"bytes": 0}
    assert parsed.status_code == 200
    assert parsed.json() == {"items": CAP // 2 - 1}


@pytest.mark.asyncio
async def test_route_marker_raises_the_cap_on_that_route_only() -> None:
    app, _observed = _build()
    upload = b"x" * (3 * CAP)

    async with _client(app) as client:
        marked = await client.post("/upload", content=upload)
        marked_chunked = await client.post("/upload", content=Offered(total=3 * CAP))
        unmarked = await client.post("/echo", content=upload)
        over_route_cap = await client.post("/upload", content=b"x" * (8 * CAP + 1))

    assert marked.status_code == 200
    assert marked.json() == {"bytes": 3 * CAP}
    assert marked_chunked.json() == {"bytes": 3 * CAP}
    assert unmarked.status_code == 413
    assert over_route_cap.status_code == 413
    assert over_route_cap.json() == _too_large(8 * CAP)


@pytest.mark.asyncio
async def test_markers_on_included_router_routes_raise_or_lower_the_cap() -> None:
    app, _observed = _build()
    auth = {"Authorization": "Bearer ok"}

    async with _client(app) as client:
        archive = await client.post(
            "/imports/archive", content=b"x" * (3 * CAP), headers=auth
        )
        manifest = await client.post(
            "/imports/manifest", content=b"x" * CAP, headers=auth
        )

    assert archive.status_code == 200
    assert archive.json() == {"bytes": 3 * CAP}
    assert manifest.status_code == 413
    assert manifest.json() == _too_large(CAP // 2)


@pytest.mark.asyncio
async def test_route_marker_inside_a_mounted_application_is_honoured() -> None:
    app, _observed = _build()

    async with _client(app) as client:
        response = await client.post("/sub/upload", content=b"x" * (3 * CAP))

    assert response.status_code == 200
    assert response.json() == {"bytes": 3 * CAP}


def _multipart(size: int, boundary: str = "kit-boundary") -> bytes:
    return (
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="upload"; filename="a.bin"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + b"x" * size
        + f"\r\n--{boundary}--\r\n".encode()
    )


class Chunks:
    def __init__(self, body: bytes, *, chunk: int = CHUNK) -> None:
        self.body = body
        self.chunk = chunk
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while self.pulled < len(self.body):
            piece = self.body[self.pulled : self.pulled + self.chunk]
            self.pulled += len(piece)
            yield piece


@pytest.mark.asyncio
async def test_streamed_multipart_upload_is_capped_by_its_route_marker() -> None:
    app, _observed = _build()
    headers = {"Content-Type": "multipart/form-data; boundary=kit-boundary"}
    oversized = Chunks(_multipart(100 * CAP))

    async with _client(app) as client:
        admitted = await client.post(
            "/files", content=Chunks(_multipart(3 * CAP)), headers=headers
        )
        refused = await client.post("/files", content=oversized, headers=headers)

    assert admitted.status_code == 200
    assert admitted.json() == {"bytes": 3 * CAP}
    # Starlette's form parser lets the rejection through instead of turning
    # it into a 400.
    assert refused.status_code == 413
    assert refused.json() == _too_large(8 * CAP)
    assert oversized.pulled <= 8 * CAP + CHUNK


class BodyReadingMiddleware:
    """Reads the whole body before the app sees it, like a request logger."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", (False, True), ids=("declared", "chunked"))
async def test_body_read_by_inner_middleware_is_refused_in_the_kit_shape(
    chunked: bool,
) -> None:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    # Added first, so it runs inside the limit middleware and outside the
    # application's exception handling.
    app.add_middleware(BodyReadingMiddleware)
    install_request_body_limits(
        app, RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=None)
    )
    content: Any = Offered(total=100 * CAP) if chunked else b"x" * (CAP + 1)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        refused = await client.post("/echo", content=content)
        admitted = await client.post("/echo", content=b"x" * CAP)

    assert refused.status_code == 413
    assert refused.json() == _too_large(CAP)
    assert refused.headers["connection"] == "close"
    assert admitted.json() == {"bytes": CAP}


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", (False, True), ids=("declared", "chunked"))
async def test_anonymous_oversized_body_is_refused_before_authentication(
    chunked: bool,
) -> None:
    app, observed = _build()
    content: Any = Offered(total=100 * CAP) if chunked else b"[" + b"1," * CAP + b"1]"

    async with _client(app) as client:
        oversized = await client.post(
            "/private",
            content=content,
            headers={"Content-Type": "application/json"},
        )
        small = await client.post("/private", json={"a": 1})

    assert oversized.status_code == 413
    assert oversized.json() == _too_large(CAP)
    # The small anonymous request proves the auth dependency is live: it
    # runs once, for that request only.
    assert small.status_code == 401
    assert observed.auth_calls == 1
    assert observed.handler_calls == []


@pytest.mark.asyncio
async def test_a_stalled_body_is_refused_after_the_idle_timeout() -> None:
    app, observed = _build(
        RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=0.05)
    )

    async def stalls() -> AsyncIterator[bytes]:
        yield b"x" * 10
        await asyncio.sleep(30)
        yield b"x"

    with anyio.fail_after(5):
        async with _client(app) as client:
            response = await client.post("/echo", content=stalls())

    assert response.status_code == 408
    assert response.json() == {
        "detail": {
            "code": "request_body_timeout",
            "message": "Request body was not received in time",
        }
    }
    assert response.headers["connection"] == "close"
    assert observed.received_bytes == 10


@pytest.mark.asyncio
async def test_a_trickling_body_is_refused_after_the_total_timeout() -> None:
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP,
            idle_timeout_seconds=None,
            total_timeout_seconds=0.2,
        )
    )

    async def trickles() -> AsyncIterator[bytes]:
        for _ in range(200):
            await asyncio.sleep(0.02)
            yield b"x"

    with anyio.fail_after(5):
        async with _client(app) as client:
            response = await client.post("/echo", content=trickles())

    assert response.status_code == 408
    assert response.json()["detail"]["code"] == "request_body_timeout"


@pytest.mark.asyncio
async def test_a_body_dripped_inside_the_idle_timeout_still_ends() -> None:
    # Each byte comes well inside the idle timeout, and no total timeout is
    # set: the default minimum rate (4 KiB/s) ends it, after the pause plus
    # CAP at that rate (0.35 s) instead of after the whole body (about 5 s).
    app, observed = _build(
        RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=0.1)
    )

    async def drips() -> AsyncIterator[bytes]:
        for _ in range(CAP):
            await asyncio.sleep(0.005)
            yield b"x"

    started = anyio.current_time()
    with anyio.fail_after(30):
        async with _client(app) as client:
            response = await client.post("/echo", content=drips())

    assert response.status_code == 408
    assert response.json()["detail"]["code"] == "request_body_timeout"
    assert anyio.current_time() - started < 3
    assert observed.received_bytes < CAP


@pytest.mark.asyncio
async def test_a_body_dripped_at_the_pace_of_the_handlers_work_still_ends() -> None:
    # The client sends one byte per chunk as fast as the handler asks, and
    # the handler works 5 ms on each: the server never waits on the client,
    # but the body still has to arrive at the minimum rate.
    app, observed = _build(
        RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=0.1)
    )

    async def drips() -> AsyncIterator[bytes]:
        for _ in range(CAP):
            yield b"x"

    started = anyio.current_time()
    with anyio.fail_after(30):
        async with _client(app) as client:
            response = await client.post("/per-chunk", content=drips())

    assert response.status_code == 408, response.text
    assert response.json()["detail"]["code"] == "request_body_timeout"
    assert anyio.current_time() - started < 3
    assert observed.received_bytes < CAP


@pytest.mark.asyncio
async def test_a_handler_that_works_before_reading_is_not_charged_for_it() -> None:
    # The body is all there; the handler takes 0.6 s before it reads it,
    # twice what the rate allows for waiting on the client.
    app, _observed = _build(
        RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=0.3)
    )

    with anyio.fail_after(5):
        async with _client(app) as client:
            response = await client.post("/slow-reader", content=b"x" * 10)

    assert response.status_code == 200, response.text
    assert response.json() == {"bytes": 10}


@pytest.mark.asyncio
async def test_a_body_that_arrived_before_the_total_timeout_is_read_after_it() -> None:
    # The total timeout runs out while the handler works, but the server has
    # the whole body buffered when it reads.
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP, total_timeout_seconds=0.3, min_bytes_per_second=None
        )
    )

    with anyio.fail_after(5):
        status, body = await _raw_request(
            app, [(b"content-length", b"10")], path="/slow-reader", body=b"x" * 10
        )

    assert status == 200, body
    assert json.loads(body) == {"bytes": 10}


@pytest.mark.asyncio
async def test_a_body_read_after_the_total_timeout_passes_through_the_test_client() -> (
    None
):
    # The kit's in-process client hands the same buffered body over as two
    # messages, the bytes and then an empty end; the answer is the one a
    # server gives, not a 408 seen only in tests.
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP, total_timeout_seconds=0.3, min_bytes_per_second=None
        )
    )

    with anyio.fail_after(5):
        async with asgi_client(app) as client:
            response = await client.post("/slow-reader", content=b"x" * 10)

    assert response.status_code == 200, response.text
    assert response.json() == {"bytes": 10}


@pytest.mark.asyncio
async def test_a_body_still_arriving_after_the_total_timeout_is_refused() -> None:
    # Bytes that come after the one receive a spent bound allows are
    # refused, whatever message the end of the body arrives in.
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP, total_timeout_seconds=0.3, min_bytes_per_second=None
        )
    )

    async def two_chunks() -> AsyncIterator[bytes]:
        yield b"x" * 5
        yield b"x" * 5

    with anyio.fail_after(5):
        async with asgi_client(app) as client:
            response = await client.post("/slow-reader", content=two_chunks())

    assert response.status_code == 408, response.text
    assert response.json()["detail"]["code"] == "request_body_timeout"


@pytest.mark.asyncio
async def test_only_the_end_of_the_body_is_read_after_the_spent_receive() -> None:
    # An empty message that does not end the body is refused: let through,
    # the next receive would again be read without waiting, and so on.
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP, total_timeout_seconds=0.3, min_bytes_per_second=None
        )
    )
    parts: list[Message] = [
        {"type": "http.request", "body": b"x" * 10, "more_body": True},
        {"type": "http.request", "body": b"", "more_body": True},
        {"type": "http.request", "body": b"", "more_body": False},
    ]

    with anyio.fail_after(5):
        status, body = await _raw_request(app, [], path="/slow-reader", parts=parts)

    assert status == 408, body
    assert json.loads(body)["detail"]["code"] == "request_body_timeout"


@pytest.mark.asyncio
async def test_the_minimum_rate_gives_a_larger_cap_the_time_to_arrive() -> None:
    # A route that raises its cap to eight times the default gets eight
    # times the time: its body, arriving faster than the minimum rate but
    # for longer than the default cap is given, passes.
    app, _observed = _build(
        RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=0.1)
    )

    async def steady() -> AsyncIterator[bytes]:
        for _ in range(16):
            await asyncio.sleep(0.05)
            yield b"x" * (CAP // 2)

    with anyio.fail_after(5):
        async with _client(app) as client:
            response = await client.post("/upload", content=steady())

    assert response.status_code == 200, response.text
    assert response.json() == {"bytes": 8 * CAP}


@pytest.mark.asyncio
async def test_timeouts_stop_once_the_body_is_complete() -> None:
    app, _observed = _build(
        RequestBodyLimits(
            default_max_bytes=CAP,
            idle_timeout_seconds=0.02,
            total_timeout_seconds=0.05,
        )
    )

    with anyio.fail_after(5):
        async with _client(app) as client:
            response = await client.post("/stream", content=b"small")

    assert response.status_code == 200
    assert response.text == "part-0;part-1;part-2;"


async def _raw_request(
    app: CountingApp,
    headers: list[tuple[bytes, bytes]],
    *,
    path: str = "/echo",
    body: bytes = b"{}",
    parts: list[Message] | None = None,
) -> tuple[int, bytes]:
    messages: list[Message] = []
    pending = None if parts is None else list(parts)

    # The whole body in one message, as a server hands over a body it has
    # buffered in full; or the given messages, one per receive.
    async def receive() -> Message:
        if pending is not None:
            return pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: Message) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "server": ("test", 80),
        "client": ("client", 1234),
    }
    await app(scope, receive, send)
    status = next(m["status"] for m in messages if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in messages if m["type"] == "http.response.body"
    )
    return status, body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "message"),
    (
        ([(b"content-length", b"abc")], "Invalid Content-Length header"),
        ([(b"content-length", b"-1")], "Invalid Content-Length header"),
        (
            [(b"content-length", b"2"), (b"content-length", b"5000")],
            "Conflicting Content-Length headers",
        ),
    ),
    ids=("not-a-number", "negative", "conflicting"),
)
async def test_malformed_content_length_is_refused(
    headers: list[tuple[bytes, bytes]],
    message: str,
) -> None:
    app, observed = _build()

    status, body = await _raw_request(app, headers)

    assert status == 400
    assert json.loads(body) == {
        "detail": {"code": "invalid_content_length", "message": message}
    }
    assert observed.received_messages == 0


def test_limits_reject_values_that_would_disable_the_cap() -> None:
    for invalid in (0, -1, True, 1.5):
        with pytest.raises((TypeError, ValueError)):
            RequestBodyLimits(default_max_bytes=invalid)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            request_body_limit(invalid)  # type: ignore[arg-type]
    for invalid_seconds in (0, -1.0, float("inf"), float("nan"), True):
        with pytest.raises((TypeError, ValueError)):
            RequestBodyLimits(idle_timeout_seconds=invalid_seconds)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            RequestBodyLimits(total_timeout_seconds=invalid_seconds)  # type: ignore[arg-type]


def _form_app() -> FastAPI:
    """A route reading its own form the way the file-upload routes do."""

    app = FastAPI()

    def file_missing() -> HTTPException:
        return HTTPException(status_code=422, detail={"code": "file.missing"})

    def not_multipart() -> HTTPException:
        return HTTPException(status_code=415, detail={"code": "file.not_multipart"})

    async def read(request: Request, **options: Any) -> dict[str, Any]:
        form = await read_multipart_form(
            request, malformed=file_missing, max_files=2, max_fields=4, **options
        )
        try:
            files = [
                value for value in form.getlist("upload") if not isinstance(value, str)
            ]
            return {
                "files": [len(await file.read()) for file in files],
                "fields": {k: v for k, v in form.items() if isinstance(v, str)},
            }
        finally:
            await form.close()

    @app.post("/photos")
    @request_body_limit(8 * CAP)
    async def photos(request: Request) -> dict[str, Any]:
        return await read(request, not_multipart=not_multipart)

    @app.post("/attachments")
    @request_body_limit(8 * CAP)
    async def attachments(request: Request) -> dict[str, Any]:
        return await read(request)

    install_request_body_limits(
        app, RequestBodyLimits(default_max_bytes=CAP, idle_timeout_seconds=None)
    )
    return app


def _form_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


_FORM = {"Content-Type": "multipart/form-data; boundary=kit-boundary"}


def _form_with_field(size: int) -> bytes:
    return (
        b'--kit-boundary\r\nContent-Disposition: form-data; name="title"\r\n\r\n'
        + "Фото".encode()
        + b"\r\n"
        + _multipart(size)
    )


@pytest.mark.asyncio
async def test_form_reader_keeps_the_kit_413_for_an_oversized_form() -> None:
    app = _form_app()
    async with _form_client(app) as client:
        declared = await client.post(
            "/photos", content=_multipart(100 * CAP), headers=_FORM
        )
        streamed = await client.post(
            "/photos", content=Chunks(_multipart(100 * CAP)), headers=_FORM
        )

    for refused in (declared, streamed):
        assert refused.status_code == 413
        assert refused.json() == _too_large(8 * CAP)


@pytest.mark.asyncio
async def test_form_reader_parses_a_form_within_the_limit() -> None:
    app = _form_app()
    async with _form_client(app) as client:
        response = await client.post(
            "/photos", content=Chunks(_form_with_field(3 * CAP)), headers=_FORM
        )

    assert response.status_code == 200, response.text
    assert response.json() == {"files": [3 * CAP], "fields": {"title": "Фото"}}


@pytest.mark.asyncio
async def test_form_reader_answers_a_broken_form_with_the_routes_own_error() -> None:
    app = _form_app()
    three_files = b"".join(
        _multipart(8)[: -len(b"--kit-boundary--\r\n")] for _ in range(3)
    )
    three_files += b"--kit-boundary--\r\n"
    async with _form_client(app) as client:
        too_many_fields = await client.post(
            "/photos",
            content=b"".join(
                f'--kit-boundary\r\nContent-Disposition: form-data; name="f{index}"\r\n\r\nx\r\n'.encode()
                for index in range(5)
            )
            + b"--kit-boundary--\r\n",
            headers=_FORM,
        )
        no_boundary = await client.post(
            "/photos", content=b"x", headers={"Content-Type": "multipart/form-data"}
        )
        too_many = await client.post("/photos", content=three_files, headers=_FORM)
        json_body = await client.post("/photos", json={"upload": "x"})
        json_without_own_error = await client.post("/attachments", json={"upload": "x"})

    for malformed in (too_many_fields, no_boundary, too_many, json_without_own_error):
        assert malformed.status_code == 422, malformed.text
        assert malformed.json() == {"detail": {"code": "file.missing"}}
    assert json_body.status_code == 415
    assert json_body.json() == {"detail": {"code": "file.not_multipart"}}


# --- the budgets shared by all bodies in flight -------------------------------

LARGE = 200 * 1024
# 1.5 bytes a value: the densest JSON, some 14 MB by the kit's estimate.
DENSE = b"[" + b"{}," * (LARGE // 3) + b"{}]"
DENSE_COST = parsed_json_bytes(len(DENSE), json_value_bound(DENSE))
STREAM_HOLDS = 50_000


class Held:
    """An application whose handlers stay until told to go."""

    def __init__(self, **limits: Any) -> None:
        self.release = asyncio.Event()
        self.inside = 0
        self.most_inside = 0
        app = FastAPI()

        async def stay() -> dict[str, bool]:
            self.inside += 1
            self.most_inside = max(self.most_inside, self.inside)
            try:
                await self.release.wait()
            finally:
                self.inside -= 1
            return {"ok": True}

        @app.post("/json")
        @request_body_limit(16 * MiB)
        async def take_json(payload: Any = Body()) -> dict[str, bool]:
            return await stay()

        @app.post("/raw")
        @request_body_limit(16 * MiB)
        async def take_raw(request: Request) -> dict[str, bool]:
            await request.body()
            return await stay()

        @app.post("/stream")
        @request_body_limit(16 * MiB)
        async def take_stream(request: Request) -> dict[str, bool]:
            async for _ in stream_request_body(request, held_bytes=STREAM_HOLDS):
                pass
            return await stay()

        @app.post("/read-before-stream")
        @request_body_limit(16 * MiB)
        async def take_read(request: Request, payload: Any = Body()) -> dict[str, bool]:
            async for _ in stream_request_body(request, held_bytes=STREAM_HOLDS):
                pass
            return await stay()

        @app.post("/form")
        @request_body_limit(16 * MiB)
        async def take_form(upload: UploadFile) -> dict[str, bool]:
            return await stay()

        @app.post("/typed")
        async def take_typed(payload: list[str]) -> dict[str, bool]:
            return await stay()

        install_request_body_limits(app, RequestBodyLimits(**limits))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.tasks: list[asyncio.Task[httpx.Response]] = []

    def post(
        self,
        path: str,
        content: Any,
        content_type: str = "application/json",
        *,
        declared: int | None = None,
    ) -> asyncio.Task[httpx.Response]:
        headers = {"Content-Type": content_type}
        if declared is not None:
            headers["Content-Length"] = str(declared)
        task = asyncio.create_task(
            self.client.post(path, content=content, headers=headers)
        )
        self.tasks.append(task)
        return task

    async def settle(self, inside: int) -> None:
        """Until ``inside`` handlers run and no other one can join them."""

        with anyio.fail_after(10):
            while self.inside < inside:
                await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        assert self.inside == inside

    async def finish(self) -> list[int]:
        self.release.set()
        with anyio.fail_after(20):
            return [
                response.status_code for response in await asyncio.gather(*self.tasks)
            ]


async def _chunked(body: bytes, size: int = 50_000) -> AsyncIterator[bytes]:
    for start in range(0, len(body), size):
        yield body[start : start + size]


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True])
async def test_large_json_bodies_are_parsed_a_few_at_a_time(chunked: bool) -> None:
    held = Held(max_parsed_bytes=2 * DENSE_COST)
    for _ in range(6):
        held.post("/json", _chunked(DENSE) if chunked else DENSE)

    await held.settle(2)

    assert await held.finish() == [200] * 6


@pytest.mark.asyncio
async def test_a_small_body_does_not_wait_for_large_ones() -> None:
    held = Held(max_parsed_bytes=DENSE_COST, max_held_bytes=LARGE)
    for _ in range(4):
        held.post("/json", DENSE)
    await held.settle(1)

    # What a sign-in sends, and a long text saved in a form.
    small = [b'{"username":"a","password":"b"}', b'["' + b"n" * 60_000 + b'"]']
    for body in small:
        held.post("/json", body)
    await held.settle(3)

    assert await held.finish() == [200] * 6


@pytest.mark.asyncio
async def test_a_large_body_that_finds_no_room_in_time_gets_a_503() -> None:
    held = Held(max_parsed_bytes=DENSE_COST, wait_seconds=0.1)
    held.post("/json", DENSE)
    await held.settle(1)

    refused = await held.post("/json", DENSE)

    assert refused.status_code == 503
    assert refused.json()["detail"]["code"] == "request_capacity_busy"
    assert refused.headers["retry-after"] == "5"
    assert (await held.finish())[0] == 200
    # The refused one left nothing behind.
    assert (await held.post("/json", DENSE)).status_code == 200


@pytest.mark.asyncio
async def test_a_body_larger_than_the_whole_budget_gets_through_alone() -> None:
    held = Held(max_parsed_bytes=1, max_held_bytes=1)
    for _ in range(3):
        held.post("/json", DENSE)

    await held.settle(1)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/raw", "/form"])
async def test_the_bytes_of_all_bodies_in_flight_are_bounded(path: str) -> None:
    # All six arrive in pieces at the same time.
    held = Held(max_held_bytes=2 * LARGE)
    content_type = "application/octet-stream"
    body = b"x" * LARGE
    if path == "/form":
        content_type = "multipart/form-data; boundary=b"
        body = (
            b'--b\r\nContent-Disposition: form-data; name="upload"; filename="f"\r\n\r\n'
            + body
            + b"\r\n--b--\r\n"
        )
    for _ in range(6):
        held.post(path, _chunked(body, 20_000), content_type, declared=len(body))

    # 64 KiB of each are free, so three would be just over the budget.
    await held.settle(2)

    assert await held.finish() == [200] * 6


@pytest.mark.asyncio
async def test_the_bytes_that_arrived_count_not_the_declared_length() -> None:
    sent = [
        {"type": "http.request", "body": DENSE[:100_000], "more_body": True},
        {"type": "http.request", "body": DENSE[100_000:], "more_body": False},
    ]
    admitted = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        while (await receive()).get("more_body"):
            pass
        admitted.set()
        await asyncio.sleep(60)

    middleware = RequestBodyLimitMiddleware(
        app, limits=RequestBodyLimits(max_parsed_bytes=DENSE_COST)
    )

    async def request() -> None:
        messages = list(sent)

        async def receive() -> Message:
            if messages:
                return messages.pop(0)
            await asyncio.sleep(60)
            raise AssertionError

        async def send(message: Message) -> None:
            raise AssertionError(message)

        scope = {
            "type": "http",
            "headers": [
                (b"content-length", b"10"),
                (b"content-type", b"application/json"),
            ],
        }
        await middleware(scope, receive, send)

    first = asyncio.create_task(request())
    await asyncio.wait_for(admitted.wait(), 5)
    admitted.clear()
    second = asyncio.create_task(request())
    await asyncio.sleep(0.05)
    assert not admitted.is_set()

    # A request that is cancelled gives its share back.
    first.cancel()
    await asyncio.wait_for(admitted.wait(), 5)
    second.cancel()
    await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_client_that_leaves_while_waiting_leaves_the_queue() -> None:
    reached: list[str] = []
    let_go = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        message = await receive()
        reached.append(message["type"])
        if message["type"] == "http.request":
            await let_go.wait()

    middleware = RequestBodyLimitMiddleware(
        app, limits=RequestBodyLimits(max_parsed_bytes=DENSE_COST)
    )

    def request(leaves: asyncio.Event) -> asyncio.Task[None]:
        messages: list[Message] = [{"type": "http.request", "body": DENSE}]

        async def receive() -> Message:
            if messages:
                return messages.pop(0)
            await leaves.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            raise AssertionError(message)

        scope = {"type": "http", "headers": [(b"content-type", b"application/json")]}
        return asyncio.create_task(middleware(scope, receive, send))

    stays, leaves = asyncio.Event(), asyncio.Event()
    first = request(stays)
    await asyncio.sleep(0.02)
    second = request(leaves)
    third = request(stays)
    await asyncio.sleep(0.02)
    assert reached == ["http.request"]

    leaves.set()
    await asyncio.wait_for(second, 5)
    assert reached == ["http.request", "http.disconnect"]

    let_go.set()
    await asyncio.wait_for(asyncio.gather(first, third), 5)
    assert reached == ["http.request", "http.disconnect", "http.request"]


@pytest.mark.asyncio
async def test_a_refusal_nobody_reads_does_not_keep_its_share() -> None:
    unread = asyncio.Event()
    starts: list[int] = []
    app = FastAPI()

    @app.post("/typed")
    async def typed(payload: list[str]) -> None: ...

    middleware = RequestBodyLimitMiddleware(
        app, limits=RequestBodyLimits(max_parsed_bytes=DENSE_COST)
    )

    def request() -> asyncio.Task[None]:
        messages: list[Message] = [{"type": "http.request", "body": DENSE}]

        async def receive() -> Message:
            if messages:
                return messages.pop(0)
            await asyncio.sleep(60)
            raise AssertionError

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                starts.append(message["status"])
            await unread.wait()

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/typed",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        return asyncio.create_task(middleware(scope, receive, send))

    tasks = [request() for _ in range(3)]
    with anyio.fail_after(20):
        while len(starts) < 3:
            await asyncio.sleep(0.01)
    assert starts == [422] * 3

    unread.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 5)


@pytest.mark.asyncio
async def test_an_uploaded_file_takes_no_share_of_the_parsed_budget() -> None:
    held = Held(max_parsed_bytes=1)
    body = (
        b'--b\r\nContent-Disposition: form-data; name="upload"; filename="f"\r\n\r\n'
        + DENSE
        + b"\r\n--b--\r\n"
    )
    for _ in range(3):
        held.post("/form", body, "multipart/form-data; boundary=b")

    await held.settle(3)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
async def test_a_second_content_type_does_not_get_json_past_the_parsed_budget() -> None:
    held = Held(max_parsed_bytes=DENSE_COST)
    # FastAPI reads the first of two: this is parsed as JSON.
    headers = [("Content-Type", "application/json"), ("Content-Type", "multipart/x")]
    for _ in range(3):
        request = held.client.post("/json", content=DENSE, headers=headers)
        held.tasks.append(asyncio.create_task(request))

    await held.settle(1)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
async def test_a_second_content_type_does_not_charge_an_upload_as_json() -> None:
    held = Held(max_parsed_bytes=1)
    body = (
        b'--b\r\nContent-Disposition: form-data; name="upload"; filename="f"\r\n\r\n'
        + DENSE
        + b"\r\n--b--\r\n"
    )
    headers = [
        ("Content-Type", "multipart/form-data; boundary=b"),
        ("Content-Type", "application/json"),
    ]
    for _ in range(3):
        request = held.client.post("/form", content=body, headers=headers)
        held.tasks.append(asyncio.create_task(request))

    await held.settle(3)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("drip", [False, True])
async def test_bodies_that_stopped_arriving_do_not_keep_a_complete_one_out(
    monkeypatch: pytest.MonkeyPatch, drip: bool
) -> None:
    monkeypatch.setattr(limits_module, "_CONTESTED_PAUSE_SECONDS", 0.2)
    monkeypatch.setattr(limits_module, "_CONTESTED_CHECK_SECONDS", 0.05)
    held = Held(max_held_bytes=LARGE + LARGE // 2, wait_seconds=5)
    stopped = asyncio.Event()

    async def half() -> AsyncIterator[bytes]:
        for _ in range(10):
            yield b"x" * 20_000
        # Then nothing, or a byte now and again: neither is an upload.
        while not stopped.is_set():
            await asyncio.sleep(0.02)
            if drip:
                yield b"x"

    idle = [held.post("/raw", half(), "text/plain", declared=LARGE) for _ in range(2)]
    await asyncio.sleep(0.4)
    # Nobody else needs the room yet, so a slow client may take its time.
    assert not any(task.done() for task in idle)

    held.release.set()
    whole = await asyncio.wait_for(held.post("/raw", b"x" * LARGE, "text/plain"), 5)

    assert whole.status_code == 200
    refused = [await task for task in idle if task.done()]
    assert refused
    assert {r.status_code for r in refused} == {408}
    assert refused[0].json()["detail"]["code"] == "request_body_timeout"
    stopped.set()
    await held.finish()


@pytest.mark.asyncio
@pytest.mark.parametrize("stops", [False, True])
async def test_only_a_body_that_keeps_arriving_keeps_its_room(
    monkeypatch: pytest.MonkeyPatch, stops: bool
) -> None:
    monkeypatch.setattr(limits_module, "_CONTESTED_PAUSE_SECONDS", 0.2)
    monkeypatch.setattr(limits_module, "_CONTESTED_CHECK_SECONDS", 0.05)
    monkeypatch.setattr(limits_module, "_CONTESTED_BYTES_PER_SECOND", 100_000)
    held = Held(max_held_bytes=LARGE, wait_seconds=10)
    held.release.set()

    async def upload() -> AsyncIterator[bytes]:
        for _ in range(9):
            yield b"x" * (LARGE // 10)
            # At some 300 KB/s this takes three pauses' time.
            await asyncio.sleep(0 if stops else 0.07)
        # What was sent quickly earns no longer pause than the usual one.
        await asyncio.sleep(0.8 if stops else 0)
        yield b"x" * (LARGE - 9 * (LARGE // 10))

    first = held.post("/raw", upload(), "text/plain", declared=LARGE)
    await asyncio.sleep(0.03 if stops else 0.3)
    second = held.post("/raw", b"x" * LARGE, "text/plain")

    assert (await first).status_code == (408 if stops else 200)
    assert (await second).status_code == 200


@pytest.mark.asyncio
async def test_a_body_of_unknown_length_counts_for_what_arrived() -> None:
    # Until its end it may become as long as the route allows, 16 MiB here.
    held = Held(max_held_bytes=16 * MiB + 3 * LARGE)
    for _ in range(3):
        held.post("/raw", _chunked(b"x" * LARGE), "text/plain")

    await held.settle(3)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
async def test_bytes_past_the_declared_length_are_counted_too() -> None:
    held = Held(max_held_bytes=LARGE)
    rest = asyncio.Event()

    async def more_than_declared() -> AsyncIterator[bytes]:
        async for chunk in _chunked(b"x" * LARGE):
            yield chunk
        await rest.wait()

    held.post("/raw", more_than_declared(), "text/plain", declared=70_000)
    await asyncio.sleep(0.05)
    held.post("/raw", b"x" * LARGE, "text/plain")
    await held.settle(0)

    rest.set()
    assert await held.finish() == [200] * 2


@pytest.mark.asyncio
async def test_the_wait_for_room_is_not_the_clients_slowness() -> None:
    # 0.1 s and the time the bytes take at this rate: far less than the wait.
    held = Held(
        max_held_bytes=1,
        idle_timeout_seconds=0.1,
        min_bytes_per_second=10_000_000.0,
    )
    held.post("/raw", b"x" * LARGE, "text/plain")
    await held.settle(1)
    second = held.post("/raw", _chunked(b"x" * LARGE), "text/plain", declared=LARGE)
    await asyncio.sleep(0.4)
    assert not second.done()

    assert await held.finish() == [200, 200]


@pytest.mark.asyncio
async def test_shares_are_given_in_the_order_they_were_asked_for() -> None:
    pool = SharePool(4)
    first = object()
    assert await pool.acquire(first, 3, timeout=1)
    large = asyncio.create_task(pool.acquire(object(), 4, timeout=5))
    await asyncio.sleep(0.01)

    # There is room for one, but a stream of small ones would keep the large
    # one waiting for ever.
    assert not await pool.acquire(object(), 1, timeout=0.05)

    pool.release(first)
    assert await asyncio.wait_for(large, 1)


@pytest.mark.asyncio
async def test_those_behind_a_waiter_that_gives_up_are_served_at_once() -> None:
    pool = SharePool(4)
    assert await pool.acquire(object(), 3, timeout=1)
    large = asyncio.create_task(pool.acquire(object(), 3, timeout=0.05))
    await asyncio.sleep(0.01)
    small = asyncio.create_task(pool.acquire(object(), 1, timeout=5))

    assert not await large
    assert await asyncio.wait_for(small, 1)


@pytest.mark.asyncio
async def test_a_share_granted_to_a_request_cancelled_in_the_same_turn_comes_back() -> (
    None
):
    pool = SharePool(1)
    first = object()
    assert await pool.acquire(first, 1, timeout=1)
    waiting = asyncio.create_task(pool.acquire(object(), 1, timeout=5))
    await asyncio.sleep(0.01)

    pool.release(first)
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)

    assert waiting.cancelled()
    assert pool.used == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("chunked", [False, True])
async def test_a_streamed_body_leaves_room_for_the_others(chunked: bool) -> None:
    held = Held(
        max_held_bytes=2 * LARGE,
        max_parsed_bytes=DENSE_COST + parsed_json_bytes(LARGE, 0),
        wait_seconds=0.2,
    )
    large = DENSE * 10
    held.post("/stream", _chunked(large) if chunked else large, "application/zip")
    await held.settle(1)

    # Neither its bytes nor what they would parse into are in the way.
    held.post("/raw", b"x" * LARGE, "text/plain")
    held.post("/json", DENSE)
    await held.settle(3)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
async def test_a_streamed_body_leaves_room_while_it_arrives() -> None:
    held = Held(max_held_bytes=2 * LARGE, wait_seconds=0.2)
    held.release.set()
    rest = asyncio.Event()

    async def upload() -> AsyncIterator[bytes]:
        yield b"x" * LARGE
        await rest.wait()
        yield b"x" * (9 * LARGE)

    slow = held.post("/stream", upload(), "application/zip", declared=10 * LARGE)
    await asyncio.sleep(0.05)

    assert (await held.post("/raw", b"x" * LARGE, "text/plain")).status_code == 200
    assert not slow.done()
    rest.set()
    assert (await slow).status_code == 200


@pytest.mark.asyncio
async def test_a_mounted_application_with_limits_of_its_own_can_stream_too() -> None:
    limits = RequestBodyLimits(max_held_bytes=2 * LARGE, wait_seconds=0.2)
    inner, outer = FastAPI(), FastAPI()
    arrived, rest = asyncio.Event(), asyncio.Event()

    @inner.post("/stream")
    @request_body_limit(16 * MiB)
    async def take_stream(request: Request) -> int:
        size = 0
        async for piece in stream_request_body(request, held_bytes=STREAM_HOLDS):
            size += len(piece)
            arrived.set()
        return size

    @outer.post("/raw")
    async def take_raw(request: Request) -> int:
        return len(await request.body())

    outer.mount("/inner", inner)
    install_request_body_limits(inner, limits)
    install_request_body_limits(
        outer, dataclasses.replace(limits, default_max_bytes=16 * MiB)
    )

    async def upload() -> AsyncIterator[bytes]:
        yield b"x" * LARGE
        await rest.wait()
        yield b"x" * (9 * LARGE)

    async with asgi_client(outer) as client:
        slow = asyncio.create_task(client.post("/inner/stream", content=upload()))
        await asyncio.wait_for(arrived.wait(), 5)

        beside = await client.post("/raw", content=b"x" * LARGE)
        rest.set()

        assert beside.status_code == 200
        assert (await slow).json() == 10 * LARGE


@pytest.mark.asyncio
async def test_streamed_bodies_are_bounded_together_by_what_each_holds() -> None:
    held = Held(max_held_bytes=2 * STREAM_HOLDS)
    for _ in range(6):
        held.post("/stream", _chunked(b"x" * LARGE), "application/zip")

    await held.settle(2)

    assert await held.finish() == [200] * 6


@pytest.mark.asyncio
async def test_a_body_that_was_parsed_first_counts_in_full() -> None:
    # A body parameter is read, whole, before the dependencies and the handler.
    held = Held(max_parsed_bytes=DENSE_COST)
    for _ in range(3):
        held.post("/read-before-stream", DENSE)

    await held.settle(1)

    assert await held.finish() == [200] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("declared", [False, True])
async def test_a_streamed_body_keeps_the_cap_of_its_route(declared: bool) -> None:
    held = Held()
    size = 16 * MiB + 1
    body = _chunked(b"x" * size, MiB)

    refused = await held.post(
        "/stream", body, "application/zip", declared=size if declared else None
    )

    assert refused.status_code == 413
    assert refused.json() == _too_large(16 * MiB)


@pytest.mark.asyncio
async def test_a_streamed_body_that_stopped_does_not_keep_its_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(limits_module, "_CONTESTED_PAUSE_SECONDS", 0.2)
    monkeypatch.setattr(limits_module, "_CONTESTED_CHECK_SECONDS", 0.05)
    held = Held(max_held_bytes=STREAM_HOLDS, wait_seconds=5)
    held.release.set()

    async def half() -> AsyncIterator[bytes]:
        yield b"x" * LARGE
        await asyncio.sleep(30)

    stopped = held.post("/stream", half(), "application/zip", declared=2 * LARGE)
    await asyncio.sleep(0.05)
    whole = await asyncio.wait_for(held.post("/stream", b"x" * LARGE, "a/b"), 5)

    assert whole.status_code == 200
    assert (await stopped).status_code == 408


@pytest.mark.asyncio
async def test_a_body_is_streamed_without_the_limits_too() -> None:
    app = FastAPI()

    @app.post("/stream")
    async def take(request: Request) -> int:
        return sum([len(piece) async for piece in stream_request_body(request)])

    async with asgi_client(app) as client:
        assert (await client.post("/stream", content=b"x" * LARGE)).json() == LARGE


@pytest.mark.parametrize(
    ("value", "error"), [(0, ValueError), (True, TypeError), (1.5, TypeError)]
)
def test_what_a_streaming_route_holds_is_validated(
    value: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        stream_request_body(Request({"type": "http"}), held_bytes=value)


@pytest.mark.asyncio
async def test_the_budgets_can_be_switched_off() -> None:
    held = Held(max_parsed_bytes=None, max_held_bytes=None)
    for _ in range(4):
        held.post("/json", DENSE)

    await held.settle(4)

    assert await held.finish() == [200] * 4


@pytest.mark.parametrize(
    "body",
    [
        b"{},",
        b"[],",
        b"[1],",
        b'{"a":1},',
        b"1.5,",
        b'"ab",',
        '"жж",'.encode(),
        b"[{}],",
    ],
)
def test_the_estimate_is_never_below_what_parsing_costs(body: bytes) -> None:
    document = b"[" + body * (LARGE // len(body)) + b"0]"
    tracemalloc.start()
    try:
        parsed = json.loads(document)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert parsed
    assert parsed_json_bytes(len(document), json_value_bound(document)) >= peak


@pytest.mark.parametrize(
    ("option", "value", "error"),
    [
        ("max_held_bytes", 0, ValueError),
        ("max_parsed_bytes", True, TypeError),
        ("wait_seconds", None, TypeError),
        ("wait_seconds", 0, ValueError),
    ],
)
def test_the_budgets_are_validated(
    option: str, value: Any, error: type[Exception]
) -> None:
    with pytest.raises(error):
        RequestBodyLimits(**{option: value})
