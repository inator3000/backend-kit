"""VAPID keys (RFC 8292): the application server's identity to push services.

The browser binds a subscription to the public key it was created with, so the
key pair is installation state: generate it once
(``python -m inator_backend_kit.push generate-vapid-keys``), keep the private
half with the deployment's other secrets and never rotate it casually. A new
key makes every stored subscription useless; the UI kit's
``usePushNotifications`` notices the changed key and subscribes again.

The private key is the raw 32-byte P-256 scalar in unpadded base64url, the
format ``web-push generate-vapid-keys`` prints too. It never appears in a
``repr`` and no error message quotes it.
"""

from __future__ import annotations

import base64
import binascii
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from urllib.parse import urlsplit

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ..env import _source

VAPID_PRIVATE_KEY_ENV = "WEB_PUSH_VAPID_PRIVATE_KEY"
VAPID_SUBJECT_ENV = "WEB_PUSH_VAPID_SUBJECT"
# RFC 8292 caps a token's lifetime at 24 hours; push services refuse longer.
VAPID_TOKEN_SECONDS = 12 * 60 * 60


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    text = value.strip()
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as error:
        raise ValueError("not unpadded base64url") from error


def _check_subject(subject: str) -> str:
    subject = subject.strip()
    parts = urlsplit(subject)
    if parts.scheme == "mailto" and "@" in parts.path:
        return subject
    if parts.scheme == "https" and parts.hostname:
        return subject
    raise ValueError(
        "the VAPID subject must be a mailto: address or an https: URL "
        "(push services contact it when the application misbehaves)"
    )


@dataclass(frozen=True)
class VapidConfig:
    """The application server's VAPID key pair and contact subject."""

    private_key: str = field(repr=False)
    subject: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "subject", _check_subject(self.subject))
        # Fails here, at start-up, rather than at the first push.
        self._signing_key  # noqa: B018

    @cached_property
    def _signing_key(self) -> ec.EllipticCurvePrivateKey:
        try:
            raw = b64url_decode(self.private_key)
        except ValueError:
            raw = b""
        if len(raw) != 32:
            raise ValueError(
                "the VAPID private key must be a raw 32-byte P-256 key in "
                "base64url (generate one with "
                "`python -m inator_backend_kit.push generate-vapid-keys`)"
            )
        try:
            return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
        except ValueError:
            raise ValueError("the VAPID private key is not a valid P-256 key") from None

    @cached_property
    def public_key(self) -> str:
        """The ``applicationServerKey`` the browser subscribes with (base64url)."""

        return b64url_encode(
            self._signing_key.public_key().public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
        )

    def authorization(self, endpoint: str, *, now: float | None = None) -> str:
        """The ``Authorization`` header value for one push service origin."""

        parts = urlsplit(endpoint)
        audience = f"{parts.scheme}://{parts.netloc}"
        issued = int(time.time() if now is None else now)
        token = jwt.encode(
            {"aud": audience, "exp": issued + VAPID_TOKEN_SECONDS, "sub": self.subject},
            self._signing_key,
            algorithm="ES256",
            headers={"typ": "JWT"},
        )
        return f"vapid t={token},k={self.public_key}"


def generate_vapid_keys() -> tuple[str, str]:
    """A new ``(private_key, public_key)`` pair, both base64url."""

    key = ec.generate_private_key(ec.SECP256R1())
    private_raw = key.private_numbers().private_value.to_bytes(32, "big")
    private = b64url_encode(private_raw)
    return private, VapidConfig(private, "mailto:keygen@example.invalid").public_key


def vapid_config_from_env(
    environ: Mapping[str, str] | None = None,
) -> VapidConfig | None:
    """The VAPID config from ``WEB_PUSH_VAPID_PRIVATE_KEY`` and ``..._SUBJECT``.

    Neither set: ``None`` (push is off for this installation). One without the
    other, or a malformed value: ``RuntimeError`` naming the variable, at
    start-up. The message never contains the key.
    """

    source = _source(environ)
    private_key = source.get(VAPID_PRIVATE_KEY_ENV, "").strip()
    subject = source.get(VAPID_SUBJECT_ENV, "").strip()
    if not private_key and not subject:
        return None
    if not private_key:
        raise RuntimeError(f"{VAPID_PRIVATE_KEY_ENV} is required when {VAPID_SUBJECT_ENV} is set")
    if not subject:
        raise RuntimeError(f"{VAPID_SUBJECT_ENV} is required when {VAPID_PRIVATE_KEY_ENV} is set")
    try:
        _check_subject(subject)
    except ValueError as error:
        raise RuntimeError(f"{VAPID_SUBJECT_ENV}: {error}") from None
    try:
        return VapidConfig(private_key=private_key, subject=subject)
    except ValueError as error:
        raise RuntimeError(f"{VAPID_PRIVATE_KEY_ENV}: {error}") from None


__all__ = [
    "VAPID_PRIVATE_KEY_ENV",
    "VAPID_SUBJECT_ENV",
    "VapidConfig",
    "generate_vapid_keys",
    "vapid_config_from_env",
]
