from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import httpx

# Served the way the applications serve themselves: uvicorn imports the app
# module by name after it has configured its own logging.
APP_MODULE = """
from fastapi import FastAPI

from inator_backend_kit.access_log import install_query_string_free_access_log

install_query_string_free_access_log()

app = FastAPI()


@app.get("/api/documents")
async def documents(search: str = "") -> dict[str, int]:
    return {"matches": 0}
"""


def _serve_one_search(tmp_path: Path, query: str) -> str:
    (tmp_path / "search_app.py").write_text(APP_MODULE, encoding="utf-8")
    socket_path = tmp_path / "uvicorn.sock"
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "search_app:app",
            "--app-dir",
            str(tmp_path),
            "--uds",
            str(socket_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        transport = httpx.HTTPTransport(uds=str(socket_path))
        with httpx.Client(transport=transport, base_url="http://app") as client:
            deadline = time.monotonic() + 20
            while True:
                try:
                    response = client.get(f"/api/documents?{query}")
                    break
                except httpx.TransportError:
                    if server.poll() is not None or time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
        assert response.status_code == 200
    finally:
        server.terminate()
        output, _ = server.communicate(timeout=20)
    return output


def test_the_access_log_keeps_the_path_but_not_what_was_searched(
    tmp_path: Path,
) -> None:
    output = _serve_one_search(tmp_path, "search=hiv%20test&limit=20")

    assert '"GET /api/documents HTTP/1.1" 200' in output
    assert "hiv" not in output
    assert "search=" not in output
