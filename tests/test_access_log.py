from __future__ import annotations

import logging
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from inator_backend_kit.access_log import AccessLogPolicy, install_private_access_log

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


# The one setting of `setup_inator_app`, over a real server.
PRIVATE_APP_MODULE = """
from types import SimpleNamespace

from fastapi import APIRouter, FastAPI, WebSocket

from inator_backend_kit.access_log import AccessLogPolicy
from inator_backend_kit.app import setup_inator_app

app = FastAPI()


@app.websocket("/api/live")
async def live(socket: WebSocket) -> None:
    await socket.accept()
    await socket.close()


async def get_db():
    yield None


async def checked(db, log_prefix) -> None:
    return None


empty = APIRouter()
setup_inator_app(
    app,
    auth=SimpleNamespace(
        auth_router=empty, tokens_router=empty, invites_router=empty, bootstrap_check=checked
    ),
    get_db=get_db,
    invite_model=object,
    log_prefix="[test]",
    static_dir="/nonexistent",
    access_log=AccessLogPolicy(secret_paths=("/l/{token}",)),
)
"""


def _serve_private(tmp_path: Path, targets: list[tuple[str, str]]) -> str:
    (tmp_path / "private_app.py").write_text(PRIVATE_APP_MODULE, encoding="utf-8")
    socket_path = tmp_path / "uvicorn.sock"
    server = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "private_app:app",
            "--app-dir", str(tmp_path), "--uds", str(socket_path),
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
                    client.get("/api/health")
                    break
                except httpx.TransportError:
                    if server.poll() is not None or time.monotonic() > deadline:
                        raise
                    time.sleep(0.05)
            for method, target in targets:
                client.request(method, target)
    finally:
        server.terminate()
        output, _ = server.communicate(timeout=20)
    return output


def test_codes_in_paths_and_query_strings_stay_out_of_the_log(tmp_path: Path) -> None:
    output = _serve_private(
        tmp_path,
        [
            ("GET", "/api/workspace-invites/SECRET1"),
            ("POST", "/api/workspace-invites/SECRET2/accept"),
            ("GET", "/join/SECRET3"),
            ("DELETE", "/api/invites/SECRET4"),
            ("GET", "/l/SECRET5/photo"),
            ("GET", "/api/auth/oidc/sso/callback?code=SECRET6&state=SECRET7"),
            ("GET", "/reset-password?code=SECRET8"),
            ("GET", "/register?invite=SECRET9"),
            ("DELETE", "/api/invites/by-id/0190-abc"),
            ("GET", "/api/workspaces/7/invites/42"),
        ],
    )

    assert "SECRET" not in output
    for line in (
        '"GET /api/workspace-invites/{code} HTTP/1.1"',
        '"POST /api/workspace-invites/{code}/accept HTTP/1.1"',
        '"GET /join/{code} HTTP/1.1"',
        '"DELETE /api/invites/{code} HTTP/1.1"',
        '"GET /l/{token}/photo HTTP/1.1"',
        '"GET /api/auth/oidc/sso/callback HTTP/1.1"',
        '"GET /reset-password HTTP/1.1"',
        '"GET /register HTTP/1.1"',
        # An id is no secret, and the log is read to find things.
        '"DELETE /api/invites/by-id/0190-abc HTTP/1.1"',
        '"GET /api/workspaces/7/invites/42 HTTP/1.1"',
    ):
        assert line in output


def _logged(caplog: pytest.LogCaptureFixture, logger: str, message: str, *args: object) -> str:
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=logger):
        logging.getLogger(logger).info(message, *args)
    return caplog.records[-1].getMessage()


def test_a_websocket_line_is_treated_alike_and_other_lines_are_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    loggers = [logging.getLogger(name) for name in ("uvicorn.access", "uvicorn.error")]
    before = [list(logger.filters) for logger in loggers]
    try:
        install_private_access_log(AccessLogPolicy(secret_paths=("/ws/{token}",)))
        install_private_access_log(AccessLogPolicy(secret_paths=("/live/{token}",)))

        line = _logged(
            caplog, "uvicorn.error", '%s - "WebSocket %s" [accepted]', "::1", "/live/abc?ticket=xyz"
        )
        assert line == '::1 - "WebSocket /live/{token}" [accepted]'
        # The later policy replaced the earlier one.
        assert "/ws/abc" in _logged(
            caplog, "uvicorn.error", '%s - "WebSocket %s" 403', "::1", "/ws/abc"
        )
        other = _logged(caplog, "uvicorn.error", "Uvicorn running on %s", "http://[::1]/live/abc?x")
        assert other == "Uvicorn running on http://[::1]/live/abc?x"
    finally:
        for logger, filters in zip(loggers, before, strict=True):
            logger.filters[:] = filters


@pytest.mark.parametrize("path", ["/l/token", "l/{token}"])
def test_a_secret_path_names_its_secret(path: str) -> None:
    with pytest.raises(ValueError):
        AccessLogPolicy(secret_paths=(path,))


@pytest.mark.parametrize(
    ("requested", "logged"),
    [
        ("/by-login/a%40example.test", "/by-login/{login}"),
        # uvicorn decodes the path and quotes it again: %2F arrives as "/".
        ("/by-login/team/a%40example.test", "/by-login/{login}"),
        ("/by-login//team//a/?page=2", "/by-login/{login}"),
        ("/w/7/files/reports/2026.pdf", "/w/{space}/files/{name}"),
        ("/by-login", "/by-login"),
        ("/by-loginx/a", "/by-loginx/a"),
    ],
)
def test_a_secret_that_may_hold_a_slash_is_cut_to_the_end_of_the_path(
    caplog: pytest.LogCaptureFixture, requested: str, logged: str
) -> None:
    logger = logging.getLogger("uvicorn.access")
    before = list(logger.filters)
    try:
        install_private_access_log(
            AccessLogPolicy(secret_paths=("/by-login/{login:path}", "/w/{space}/files/{name:path}"))
        )
        line = _logged(
            caplog, "uvicorn.access", '%s - "%s %s HTTP/%s" %d', "::1", "GET", requested, "1.1", 200
        )
    finally:
        logger.filters[:] = before
    assert line == f'::1 - "GET {logged} HTTP/1.1" 200'


@pytest.mark.parametrize("path", ["/files/{name:path}/raw", "/{a:path}/{b:path}"])
def test_a_secret_that_takes_the_rest_of_the_path_comes_last(path: str) -> None:
    with pytest.raises(ValueError, match="comes last"):
        AccessLogPolicy(secret_paths=(path,))
