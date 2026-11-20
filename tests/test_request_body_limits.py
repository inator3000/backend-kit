from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import anyio
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
import httpx
import pytest

from inator_backend_kit.request_body_limits import (
    RequestBodyLimits,
    install_request_body_limits,
    read_multipart_form,
    request_body_limit,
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
