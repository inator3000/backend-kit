"""A local HTTP server for the provider's pictures, counting what is asked."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

from PIL import Image

RED = (220, 30, 30)
BLUE = (30, 30, 220)


def png(colour: tuple[int, int, int], size: tuple[int, int] = (300, 200), fmt: str = "PNG") -> bytes:
    out = BytesIO()
    Image.new("RGB", size, colour).save(out, fmt)
    return out.getvalue()


def noisy_png(colour: tuple[int, int, int], edge: int = 96) -> bytes:
    """A PNG mostly ``colour`` whose noise keeps it from compressing: its
    base64 is longer than a URL column (2048)."""

    import random

    rng = random.Random(7)
    image = Image.new("RGB", (edge, edge), colour)
    pixels = image.load()
    for x in range(edge):
        for y in range(edge):
            pixels[x, y] = tuple(min(255, max(0, c + rng.randint(-12, 12))) for c in colour)
    out = BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


# (status, headers, body) for a path; a callable body is written in pieces.
type Answer = tuple[int, dict[str, str], bytes | Callable[[BaseHTTPRequestHandler], None]]


@dataclass
class PictureServer:
    port: int = 0
    routes: dict[str, Answer] = field(default_factory=dict)
    hits: Counter[str] = field(default_factory=Counter)
    headers_seen: list[dict[str, str]] = field(default_factory=list)
    # Each request's path with its query, in order.
    paths_seen: list[str] = field(default_factory=list)

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def image(self, path: str, colour: tuple[int, int, int]) -> str:
        self.routes[path] = (200, {"Content-Type": "image/png"}, png(colour))
        return self.url(path)

    def redirect(self, path: str, location: str) -> str:
        self.routes[path] = (302, {"Location": location}, b"")
        return self.url(path)


def _stream(size: int) -> Callable[[BaseHTTPRequestHandler], None]:
    """A body of ``size`` bytes without a Content-Length (ends at close)."""

    def write(handler: BaseHTTPRequestHandler) -> None:
        chunk = b"\0" * 65536
        sent = 0
        try:
            while sent < size:
                handler.wfile.write(chunk)
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    return write


def slow(seconds: float) -> Callable[[BaseHTTPRequestHandler], None]:
    def write(handler: BaseHTTPRequestHandler) -> None:
        time.sleep(seconds)
        try:
            handler.wfile.write(png(RED))
        except (BrokenPipeError, ConnectionResetError):
            pass

    return write


stream = _stream


@contextmanager
def picture_server() -> Iterator[PictureServer]:
    state = PictureServer()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            state.hits[path] += 1
            state.paths_seen.append(self.path)
            state.headers_seen.append({k.lower(): v for k, v in self.headers.items()})
            status, headers, body = state.routes.get(path, (404, {}, b""))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            if isinstance(body, bytes):
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.end_headers()
                body(self)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    state.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
