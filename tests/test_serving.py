"""``serve_app``: SIGTERM ends the server and runs the lifespan shutdown even
while a server-sent-events stream is open.

With uvicorn's default an open stream kept the process alive after SIGTERM
("Waiting for connections to close") until Docker killed it, and the
application's shutdown (workers, database pool) never ran.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import httpx
import pytest

from inator_backend_kit import app_starter, serve_app

APP = """
import asyncio
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import StreamingResponse


@asynccontextmanager
async def lifespan(app):
    yield
    print("LIFESPAN-SHUTDOWN-RAN", flush=True)


app = FastAPI(lifespan=lifespan)


@app.get("/events")
async def events():
    async def frames():
        while True:
            yield b"data: tick\\n\\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(frames(), media_type="text/event-stream")
"""

RUNNER = """
import sys

from inator_backend_kit import serve_app

serve_app("stream_app:app", "127.0.0.1", int(sys.argv[1]), graceful_shutdown_seconds=1)
"""


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_sigterm_ends_an_open_stream_and_runs_the_lifespan_shutdown(
    tmp_path: Path,
) -> None:
    (tmp_path / "stream_app.py").write_text(textwrap.dedent(APP))
    (tmp_path / "runner.py").write_text(textwrap.dedent(RUNNER))
    port = _free_port()
    environment = {
        key: value for key, value in os.environ.items() if "proxy" not in key.lower()
    }
    server = subprocess.Popen(
        [sys.executable, "runner.py", str(port)],
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            deadline = time.monotonic() + 15
            while True:
                try:
                    stream = client.stream("GET", "/events", timeout=5)
                    response = stream.__enter__()
                    break
                except httpx.TransportError:
                    if time.monotonic() > deadline:
                        raise
                    time.sleep(0.1)
            assert response.status_code == 200
            # Keep the iterator: dropping it closes the stream client-side.
            frames = response.iter_raw()
            next(frames)

            server.send_signal(signal.SIGTERM)
            output, _ = server.communicate(timeout=10)
            stream.__exit__(None, None, None)
    finally:
        if server.poll() is None:
            server.kill()
            server.communicate()

    assert "LIFESPAN-SHUTDOWN-RAN" in output, output


def test_the_bound_must_be_positive_and_set_one_way() -> None:
    with pytest.raises(ValueError, match="graceful_shutdown_seconds"):
        serve_app("app:app", "127.0.0.1", 8000, graceful_shutdown_seconds=0)
    with pytest.raises(TypeError, match="graceful_shutdown_seconds"):
        app_starter("app:app", timeout_graceful_shutdown=3)("127.0.0.1", 8000)
