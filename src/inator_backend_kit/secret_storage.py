"""File-backed AES-256-GCM encryption of recoverable application secrets.

Key material lives in a private keyring file, never in the database or the
environment. Every write uses a fresh 96-bit nonce. The envelope is::

    <prefix><key id>:<urlsafe base64 of nonce || ciphertext || tag>

and the associated data, by default, is the header ``<prefix><key id>:``
followed by the column purpose, so a value moved to another column, relabelled
with another key id or stripped of its prefix no longer authenticates. This is
the format Steaminator (``steaminator:enc:v1:``) and Mailinator
(``mailinator:enc:v1:``) already store; a `SecretStorageFormat` with their
prefix reads their data unchanged and writes byte-compatible envelopes.

The keyring document is JSON version 1: the active key id, every retained
decryption key (32 bytes, urlsafe base64) and, when the format asks for one, a
separate stable ``lookup_key`` for blind-index digests that must survive key
rotation. Errors never carry key material, plaintext, ciphertext or paths:
`SecretStorageError` messages are safe for operation logs.

AES-GCM comes from ``cryptography``, installed by the ``secrets`` extra
(``inator-backend-kit[secrets]``). Importing this module does not need it.
"""

from __future__ import annotations

import base64
import binascii
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

KEYRING_FILE_ENV = "DATA_ENCRYPTION_KEYRING_FILE"
DEFAULT_KEYRING_FILE = Path("/app/data-secrets/keyring.json")
KEYRING_VERSION = 1
MAX_KEYRING_BYTES = 64 * 1024
MAX_KEYRING_KEYS = 100

_NONCE_BYTES = 12
_TAG_BYTES = 16
_KEY_BYTES = 32
_KEY_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z")
# Printable ASCII without spaces, ending in the separator before the key id.
_ENVELOPE_PREFIX = re.compile(r"[!-~]{0,63}:\Z")


class SecretStorageError(RuntimeError):
    """A value-free secret-storage failure, safe to write to operation logs."""


AssociatedData = Callable[[str, str, str], bytes]
"""Build the authenticated data from ``(envelope prefix, key id, purpose)``."""


def header_and_purpose(prefix: str, key_id: str, purpose: str) -> bytes:
    """The envelope header ``<prefix><key id>:`` followed by the purpose.

    Steaminator's and Mailinator's associated data, byte for byte.
    """

    return f"{prefix}{key_id}:{purpose}".encode("utf-8")


@dataclass(frozen=True)
class SecretStorageFormat:
    """How one application's envelopes and keyring documents look.

    ``envelope_prefix`` names the application and envelope version, ending in
    ``:``. ``lookup_key`` says whether the keyring document carries a
    ``lookup_key`` (required when true, refused when false).
    ``associated_data`` builds the AEAD associated data; the default is
    `header_and_purpose`. Changing any of these for an application with
    stored data makes that data unreadable.
    """

    envelope_prefix: str
    lookup_key: bool = False
    associated_data: AssociatedData = header_and_purpose

    def __post_init__(self) -> None:
        if not isinstance(self.envelope_prefix, str) or not _ENVELOPE_PREFIX.fullmatch(
            self.envelope_prefix
        ):
            raise ValueError(
                "envelope_prefix must be at most 64 printable ASCII characters "
                "without spaces, ending in ':'"
            )
        if not callable(self.associated_data):
            raise TypeError("associated_data must be callable")


def _cryptography() -> tuple[Any, type[Exception]]:
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise SecretStorageError(
            "Secret storage needs the cryptography package; "
            "install inator-backend-kit[secrets]"
        ) from None
    return AESGCM, InvalidTag


def _decode_b64(value: object) -> bytes:
    if not isinstance(value, str):
        raise ValueError("Not base64 text")
    return base64.b64decode(value, altchars=b"-_", validate=True)


def _encode_b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii")


def _decode_key(value: object) -> bytes:
    decoded = _decode_b64(value)
    if len(decoded) != _KEY_BYTES:
        raise ValueError("Invalid key length")
    return decoded


def _require_purpose(purpose: object) -> str:
    if not isinstance(purpose, str) or not purpose:
        raise ValueError("A secret purpose must be a non-empty string")
    return purpose


def _new_key_id(existing: Mapping[str, bytes]) -> str:
    while True:
        key_id = secrets.token_hex(8)
        if key_id not in existing:
            return key_id


_INVALID_KEYRING = "Encryption keyring is invalid"


@dataclass(frozen=True, kw_only=True, eq=False, repr=False)
class Keyring:
    """The active key, every retained decryption key and the lookup key.

    Encrypt uses the active key; decrypt uses whichever retained key the
    envelope names, so rotation never strands a stored value. Instances
    never show key material in ``repr``.
    """

    storage_format: SecretStorageFormat
    active: str
    keys: Mapping[str, bytes] = field()
    lookup_key: bytes | None = None

    def __post_init__(self) -> None:
        keys = dict(self.keys) if isinstance(self.keys, Mapping) else None
        if (
            not isinstance(self.storage_format, SecretStorageFormat)
            or keys is None
            or not 1 <= len(keys) <= MAX_KEYRING_KEYS
            or any(
                not isinstance(key_id, str) or not _KEY_ID.fullmatch(key_id)
                for key_id in keys
            )
            or any(
                not isinstance(key, bytes) or len(key) != _KEY_BYTES
                for key in keys.values()
            )
            or not isinstance(self.active, str)
            or self.active not in keys
            or self.storage_format.lookup_key != (self.lookup_key is not None)
            or (
                self.lookup_key is not None
                and (
                    not isinstance(self.lookup_key, bytes)
                    or len(self.lookup_key) != _KEY_BYTES
                )
            )
        ):
            raise SecretStorageError(_INVALID_KEYRING)
        object.__setattr__(self, "keys", MappingProxyType(keys))

    def __repr__(self) -> str:
        return f"Keyring(active={self.active!r}, keys={len(self.keys)})"

    @classmethod
    def from_document(
        cls,
        document: object,
        storage_format: SecretStorageFormat,
    ) -> Keyring:
        """Parse a version-1 keyring document; refuse anything else."""

        fields = {"version", "active", "keys"}
        if storage_format.lookup_key:
            fields.add("lookup_key")
        try:
            if (
                not isinstance(document, dict)
                or set(document) != fields
                or type(document["version"]) is not int
                or document["version"] != KEYRING_VERSION
                or not isinstance(document["keys"], dict)
            ):
                raise ValueError("Invalid keyring format")
            return cls(
                storage_format=storage_format,
                active=document["active"],
                keys={
                    key_id: _decode_key(value)
                    for key_id, value in document["keys"].items()
                },
                lookup_key=(
                    _decode_key(document["lookup_key"])
                    if storage_format.lookup_key
                    else None
                ),
            )
        except (ValueError, KeyError, TypeError, binascii.Error):
            raise SecretStorageError(_INVALID_KEYRING) from None

    @classmethod
    def generate(cls, storage_format: SecretStorageFormat) -> Keyring:
        """A new keyring with one random active key (and lookup key)."""

        key_id = _new_key_id({})
        return cls(
            storage_format=storage_format,
            active=key_id,
            keys={key_id: secrets.token_bytes(_KEY_BYTES)},
            lookup_key=(
                secrets.token_bytes(_KEY_BYTES) if storage_format.lookup_key else None
            ),
        )

    def with_new_active_key(self) -> Keyring:
        """Add a random key and make it active; keep every old key and the lookup key."""

        if len(self.keys) >= MAX_KEYRING_KEYS:
            raise SecretStorageError(
                "Keyring rotation limit reached; review retained key history"
            )
        key_id = _new_key_id(self.keys)
        return Keyring(
            storage_format=self.storage_format,
            active=key_id,
            keys={**self.keys, key_id: secrets.token_bytes(_KEY_BYTES)},
            lookup_key=self.lookup_key,
        )

    def document(self) -> dict[str, object]:
        """The version-1 document; for protected file writes only, never logs or APIs."""

        document: dict[str, object] = {
            "version": KEYRING_VERSION,
            "active": self.active,
            "keys": {key_id: _encode_b64(key) for key_id, key in self.keys.items()},
        }
        if self.lookup_key is not None:
            document["lookup_key"] = _encode_b64(self.lookup_key)
        return document

    def _associated_data(self, key_id: str, purpose: str) -> bytes:
        data = self.storage_format.associated_data(
            self.storage_format.envelope_prefix, key_id, purpose
        )
        if not isinstance(data, bytes):
            raise TypeError("associated_data must return bytes")
        return data

    def encrypt(self, value: str, purpose: str) -> str:
        """Encrypt ``value`` for ``purpose`` under the active key."""

        try:
            if not isinstance(value, str):
                raise TypeError("A secret value must be a string")
            purpose = _require_purpose(purpose)
            header = f"{self.storage_format.envelope_prefix}{self.active}:"
            aesgcm, _ = _cryptography()
            nonce = os.urandom(_NONCE_BYTES)
            payload = aesgcm(self.keys[self.active]).encrypt(
                nonce,
                value.encode("utf-8"),
                self._associated_data(self.active, purpose),
            )
            return header + _encode_b64(nonce + payload)
        except (ValueError, KeyError, TypeError, OverflowError, UnicodeError):
            raise SecretStorageError(
                "Secret cannot be encrypted; check encryption keyring"
            ) from None

    def decrypt(self, value: str, purpose: str) -> str:
        """Authenticate and decrypt an envelope written for ``purpose``.

        Plaintext, an unknown key id, another purpose or prefix, and any
        changed byte are all refused with the same value-free error.
        """

        aesgcm, invalid_tag = _cryptography()
        prefix = self.storage_format.envelope_prefix
        try:
            if not isinstance(value, str) or not value.startswith(prefix):
                raise ValueError("Not an envelope of this format")
            purpose = _require_purpose(purpose)
            key_id, encoded = value[len(prefix) :].split(":", 1)
            key = self.keys[key_id]
            payload = _decode_b64(encoded)
            if len(payload) < _NONCE_BYTES + _TAG_BYTES:
                raise ValueError("Invalid encrypted payload")
            plaintext = aesgcm(key).decrypt(
                payload[:_NONCE_BYTES],
                payload[_NONCE_BYTES:],
                self._associated_data(key_id, purpose),
            )
            return plaintext.decode("utf-8")
        except (ValueError, KeyError, TypeError, invalid_tag, UnicodeError, binascii.Error):
            raise SecretStorageError(
                "Stored secret cannot be authenticated; check encryption keyring"
            ) from None

    def is_active(self, value: str) -> bool:
        """Whether an envelope names the active key.

        This reads the marker only; decrypt the value before trusting it.
        """

        return isinstance(value, str) and value.startswith(
            f"{self.storage_format.envelope_prefix}{self.active}:"
        )

    def lookup_digest(self, value: str, *, domain: str) -> str:
        """HMAC-SHA256 of ``domain``, a NUL byte and ``value`` under the lookup key.

        A deterministic blind index for equality lookups over an encrypted
        column. The lookup key never rotates with the encryption keys, so
        stored digests stay valid. ``domain`` separates indexes; it must be
        ASCII without a NUL byte (Steaminator: ``steaminator:proxy-url:v1``).
        """

        if self.lookup_key is None:
            raise SecretStorageError("Encryption keyring has no lookup key")
        if not isinstance(domain, str) or not domain or "\0" in domain or not domain.isascii():
            raise ValueError("A lookup domain must be non-empty ASCII without a NUL byte")
        if not isinstance(value, str):
            raise TypeError("A lookup value must be a string")
        message = domain.encode("ascii") + b"\0" + value.encode("utf-8")
        return hmac.new(self.lookup_key, message, hashlib.sha256).hexdigest()


def keyring_path_from_env(
    name: str = KEYRING_FILE_ENV,
    *,
    default: str | Path = DEFAULT_KEYRING_FILE,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Where the keyring file lives; a set-but-blank variable is refused.

    The variable holds a path, never key material.
    """

    values = os.environ if environ is None else environ
    path = values.get(name, str(default)).strip()
    if not path:
        raise SecretStorageError(f"{name} must point to a protected keyring file")
    return Path(path)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    document: dict[str, object] = {}
    for name, value in pairs:
        if name in document:
            raise ValueError("Duplicate keyring field")
        document[name] = value
    return document


def read_keyring(path: Path, storage_format: SecretStorageFormat) -> Keyring:
    """Read a private keyring file without following a symlink.

    The file must be a regular file with no group or other permission bits
    (0600 or 0400) and at most ``MAX_KEYRING_BYTES``; its contents are never
    shown in an error.
    """

    try:
        # O_NONBLOCK lets the regular-file check refuse a FIFO without waiting
        # for a writer; it has no effect on a regular file.
        fd = os.open(
            path,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0),
        )
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise SecretStorageError(
                    "Encryption keyring must be a private regular file (mode 0600 or 0400)"
                )
            data = stream.read(MAX_KEYRING_BYTES + 1)
        if len(data) > MAX_KEYRING_BYTES:
            raise SecretStorageError(_INVALID_KEYRING)
        document = json.loads(data, object_pairs_hook=_unique_object)
    except (OSError, ValueError, UnicodeError, RecursionError):
        raise SecretStorageError(
            "Encryption keyring is missing, unreadable or invalid"
        ) from None
    return Keyring.from_document(document, storage_format)


@contextmanager
def keyring_file_lock(path: Path) -> Iterator[None]:
    """Serialize keyring writers sharing a volume, through ``<name>.lock``."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_fd = os.open(
        path.with_name(path.name + ".lock"),
        os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    with os.fdopen(lock_fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_keyring_file(path: Path, keyring: Keyring) -> None:
    """Replace ``path`` atomically with a 0600 file; fsync it and its directory.

    Hold `keyring_file_lock` around the read-modify-write that calls this.
    """

    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".keyring-", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(keyring.document(), stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        dir_fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if temporary is not None:
            os.unlink(temporary)


def initialize_keyring_file(path: Path, storage_format: SecretStorageFormat) -> bool:
    """Create a keyring at ``path`` unless one exists; True when it was created.

    An existing file (or symlink) is only validated, without creating a lock
    file, so a read-only secret mount works. Callers that serve a database
    must first prove the database has no encrypted data (see
    ``inator_backend_kit.secret_columns.ensure_database_keyring``).
    """

    if path.exists() or path.is_symlink():
        read_keyring(path, storage_format)
        return False
    with keyring_file_lock(path):
        if path.exists() or path.is_symlink():
            read_keyring(path, storage_format)
            return False
        write_keyring_file(path, Keyring.generate(storage_format))
        return True


def add_keyring_key(path: Path, storage_format: SecretStorageFormat) -> Keyring:
    """Add a new active key to the file at ``path``; never prune an old one.

    Re-encrypt afterwards and restart every writer: processes pin the
    keyring they read first.
    """

    with keyring_file_lock(path):
        updated = read_keyring(path, storage_format).with_new_active_key()
        write_keyring_file(path, updated)
        return updated


class KeyringFile:
    """A process-wide keyring, read from its file on first use and then pinned.

    ``locate`` returns the file's path and is called on every `load`, so an
    application can point it at a path parsed by its settings after import;
    the keyring is cached per path. Nothing is read at construction, so a
    model module can hold one without touching the file system on import.
    Restart every writer after changing the active key.
    """

    def __init__(
        self,
        locate: Callable[[], Path],
        storage_format: SecretStorageFormat,
    ) -> None:
        if not callable(locate):
            raise TypeError("locate must be callable")
        self._locate = locate
        self.storage_format = storage_format
        self._lock = threading.Lock()
        self._cache: dict[str, Keyring] = {}

    def path(self) -> Path:
        try:
            return Path(self._locate())
        except SecretStorageError:
            raise
        except RuntimeError as exc:
            raise SecretStorageError(str(exc)) from None

    def load(self) -> Keyring:
        key = str(self.path())
        with self._lock:
            keyring = self._cache.get(key)
            if keyring is None:
                keyring = read_keyring(Path(key), self.storage_format)
                self._cache[key] = keyring
            return keyring

    def reset(self) -> None:
        """Forget cached keyrings (offline lifecycle commands, tests)."""

        with self._lock:
            self._cache.clear()
