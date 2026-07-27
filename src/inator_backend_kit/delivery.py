"""Shared HTTP delivery hardening for browser-facing Inator applications."""

from __future__ import annotations

import gzip
import io
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


DEFAULT_INATOR_SPA_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "connect-src 'self'; "
    "font-src 'self' data:; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "img-src 'self' https: data: blob:; "
    "object-src 'none'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "worker-src 'self' blob:"
)
DEFAULT_INATOR_SPA_PERMISSIONS_POLICY = (
    "camera=(), display-capture=(), geolocation=(), microphone=(), payment=(), usb=()"
)


def _accepts_gzip(value: str) -> bool:
    explicit: float | None = None
    wildcard: float | None = None
    for item in value.split(","):
        segments = [segment.strip() for segment in item.split(";")]
        coding = segments[0].lower()
        if not coding:
            continue
        quality = 1.0
        for parameter in segments[1:]:
            name, separator, raw_value = parameter.partition("=")
            if separator and name.strip().lower() == "q":
                try:
                    quality = float(raw_value.strip())
                except ValueError:
                    quality = 0.0
                if not 0 <= quality <= 1:
                    quality = 0.0
                break
        if coding == "gzip":
            explicit = max(explicit or 0.0, quality)
        elif coding == "*":
            wildcard = max(wildcard or 0.0, quality)
    selected = explicit if explicit is not None else wildcard
    return selected is not None and selected > 0


def _is_compressible_content_type(value: str) -> bool:
    media_type = value.partition(";")[0].strip().lower()
    if media_type == "text/event-stream":
        return False
    if media_type.startswith("text/"):
        return True
    return (
        media_type
        in {
            "application/json",
            "application/javascript",
            "application/xml",
            "application/wasm",
            "image/svg+xml",
        }
        or media_type.endswith("+json")
        or media_type.endswith("+xml")
    )


def _ensure_vary_accept_encoding(headers: MutableHeaders) -> None:
    vary = {
        value.strip().lower()
        for value in headers.get("Vary", "").split(",")
        if value.strip()
    }
    if "accept-encoding" not in vary:
        headers.add_vary_header("Accept-Encoding")


@dataclass(frozen=True, slots=True)
class DeliveryConfig:
    """Compression, cache and browser-security policy for an SPA deployment.

    HSTS and CSP are deliberately opt-in because their correct values depend on
    the public TLS boundary and on the assets used by a particular application.
    The remaining headers are safe defaults for all browser-facing APIs.
    """

    gzip_minimum_size: int = 500
    gzip_compresslevel: int = 6
    immutable_asset_prefixes: tuple[str, ...] = ("/assets/",)
    immutable_cache_control: str = "public, max-age=31536000, immutable"
    html_cache_control: str = "no-cache"
    content_type_options: str = "nosniff"
    frame_options: str = "DENY"
    referrer_policy: str = "strict-origin-when-cross-origin"
    permissions_policy: str | None = None
    content_security_policy: str | None = None
    strict_transport_security: str | None = None

    def __post_init__(self) -> None:
        if self.gzip_minimum_size < 0:
            raise ValueError("gzip_minimum_size must be non-negative")
        if not 1 <= self.gzip_compresslevel <= 9:
            raise ValueError("gzip_compresslevel must be between 1 and 9")
        for prefix in self.immutable_asset_prefixes:
            if not prefix.startswith("/") or not prefix.endswith("/"):
                raise ValueError("immutable asset prefixes must start and end with '/'")


class _DeliveryHeadersMiddleware:
    """Apply cache and browser-security headers without replacing app headers."""

    def __init__(self, app: ASGIApp, *, config: DeliveryConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                self._apply_cache_headers(
                    headers,
                    path=path,
                    method=method,
                    status=message["status"],
                )
                self._apply_security_headers(headers)
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _apply_cache_headers(
        self,
        headers: MutableHeaders,
        *,
        path: str,
        method: str,
        status: int,
    ) -> None:
        cacheable_asset = (
            method in {"GET", "HEAD"}
            and status in {200, 206, 304}
            and any(
                path.startswith(prefix)
                for prefix in self.config.immutable_asset_prefixes
            )
        )
        if cacheable_asset:
            headers.setdefault(
                "Cache-Control",
                self.config.immutable_cache_control,
            )
            _ensure_vary_accept_encoding(headers)
            return

        content_type = headers.get("Content-Type", "").partition(";")[0].lower()
        if content_type == "text/html":
            headers.setdefault("Cache-Control", self.config.html_cache_control)

    def _apply_security_headers(self, headers: MutableHeaders) -> None:
        configured_headers: tuple[tuple[str, str | None], ...] = (
            ("X-Content-Type-Options", self.config.content_type_options),
            ("X-Frame-Options", self.config.frame_options),
            ("Referrer-Policy", self.config.referrer_policy),
            ("Permissions-Policy", self.config.permissions_policy),
            ("Content-Security-Policy", self.config.content_security_policy),
            (
                "Strict-Transport-Security",
                self.config.strict_transport_security,
            ),
        )
        for name, value in configured_headers:
            if value:
                headers.setdefault(name, value)


class _IdentityResponder:
    """Buffer response start until compression eligibility is known."""

    content_encoding = ""

    def __init__(self, app: ASGIApp, minimum_size: int) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.send: Send | None = None
        self.initial_message: Message | None = None
        self.started = False
        self.skip_compression = False

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        self.send = send
        await self.app(scope, receive, self._send_with_compression)

    async def _send_with_compression(self, message: Message) -> None:
        if self.send is None:  # pragma: no cover - ASGI lifecycle invariant
            raise RuntimeError("compression responder is not attached")

        message_type = message["type"]
        if message_type == "http.response.start":
            self.initial_message = message
            headers = Headers(raw=message["headers"])
            self.skip_compression = (
                message["status"] == 206
                or "content-encoding" in headers
                or not _is_compressible_content_type(headers.get("content-type", ""))
            )
            return

        if self.initial_message is None:  # pragma: no cover - invalid ASGI app
            raise RuntimeError("response body sent before response start")

        if message_type == "http.response.pathsend":
            await self.send(self.initial_message)
            await self.send(message)
            self.started = True
            return

        if message_type != "http.response.body":
            await self.send(message)
            return

        if self.skip_compression:
            if not self.started:
                self.started = True
                await self.send(self.initial_message)
            await self.send(message)
            return

        body = message.get("body", b"")
        more_body = message.get("more_body", False)
        if not self.started:
            self.started = True
            if len(body) < self.minimum_size and not more_body:
                await self.send(self.initial_message)
                await self.send(message)
                return

            compressed = self._compress(body, more_body=more_body)
            headers = MutableHeaders(raw=self.initial_message["headers"])
            _ensure_vary_accept_encoding(headers)
            if compressed != body:
                headers["Content-Encoding"] = self.content_encoding
                if more_body:
                    if "Content-Length" in headers:
                        del headers["Content-Length"]
                else:
                    headers["Content-Length"] = str(len(compressed))
                message["body"] = compressed
            await self.send(self.initial_message)
            await self.send(message)
            return

        message["body"] = self._compress(body, more_body=more_body)
        await self.send(message)

    def _compress(self, body: bytes, *, more_body: bool) -> bytes:
        return body


class _GZipResponder(_IdentityResponder):
    content_encoding = "gzip"

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int,
        *,
        compresslevel: int,
    ) -> None:
        super().__init__(app, minimum_size)
        self.buffer = io.BytesIO()
        self.compressor = gzip.GzipFile(
            mode="wb",
            fileobj=self.buffer,
            compresslevel=compresslevel,
            mtime=0,
        )

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        with self.buffer, self.compressor:
            await super().__call__(scope, receive, send)

    def _compress(self, body: bytes, *, more_body: bool) -> bytes:
        self.compressor.write(body)
        if not more_body:
            self.compressor.close()
        compressed = self.buffer.getvalue()
        self.buffer.seek(0)
        self.buffer.truncate()
        return compressed


class _RangeSafeGZipMiddleware:
    """Starlette gzip middleware that preserves HTTP byte-range semantics."""

    def __init__(
        self,
        app: ASGIApp,
        minimum_size: int = 500,
        compresslevel: int = 6,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_headers = Headers(scope=scope)
        if "range" in request_headers:
            await self.app(scope, receive, send)
            return

        if _accepts_gzip(request_headers.get("Accept-Encoding", "")):
            responder: ASGIApp = _GZipResponder(
                self.app,
                self.minimum_size,
                compresslevel=self.compresslevel,
            )
        else:
            responder = self.app
        await responder(scope, receive, send)


def install_delivery_hardening(
    app: FastAPI,
    config: DeliveryConfig | None = None,
) -> None:
    """Install gzip plus cache/security headers on a FastAPI application."""

    resolved = config or DeliveryConfig()
    app.add_middleware(
        _RangeSafeGZipMiddleware,
        minimum_size=resolved.gzip_minimum_size,
        compresslevel=resolved.gzip_compresslevel,
    )
    app.add_middleware(
        _DeliveryHeadersMiddleware,
        config=resolved,
    )


def production_spa_delivery(
    *,
    content_security_policy: str,
    include_subdomains: bool = False,
    preload_hsts: bool = False,
    **overrides: Any,
) -> DeliveryConfig:
    """Build an explicit HTTPS policy for a production single-origin SPA."""

    hsts = "max-age=31536000"
    if include_subdomains:
        hsts += "; includeSubDomains"
    if preload_hsts:
        if not include_subdomains:
            raise ValueError("HSTS preload requires include_subdomains=True")
        hsts += "; preload"
    return DeliveryConfig(
        content_security_policy=content_security_policy,
        strict_transport_security=hsts,
        **overrides,
    )


def inator_spa_delivery(
    *,
    content_security_policy: str = DEFAULT_INATOR_SPA_CONTENT_SECURITY_POLICY,
    permissions_policy: str = DEFAULT_INATOR_SPA_PERMISSIONS_POLICY,
    include_subdomains: bool = False,
    preload_hsts: bool = False,
    **overrides: Any,
) -> DeliveryConfig:
    """Build the canonical browser policy shared by Inator SPAs."""

    return production_spa_delivery(
        content_security_policy=content_security_policy,
        permissions_policy=permissions_policy,
        include_subdomains=include_subdomains,
        preload_hsts=preload_hsts,
        **overrides,
    )
