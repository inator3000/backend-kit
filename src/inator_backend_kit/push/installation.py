"""The installation's Web Push: its VAPID key pair kept as installation state,
and the store, sender and routes built on it.

Browsers bind every subscription to the public key it was made with, so the
key pair must survive restarts and image updates. ``WEB_PUSH_VAPID_PRIVATE_KEY``
(and ``WEB_PUSH_VAPID_SUBJECT``) win when set. Otherwise the private key lives
in a private file next to the encryption keyring, on the same volume and
backed up with it: ``WEB_PUSH_VAPID_KEY_FILE``, by default
``web-push-vapid.key`` in the directory of ``DATA_ENCRYPTION_KEYRING_FILE``.
The API's start creates it once (:func:`ensure_vapid_key_file`); nothing
prints or logs the private key. The subject defaults to
``BROWSER_SESSION_PUBLIC_ORIGIN``: push services contact it when the
application misbehaves.

Without a usable key (a local run with no keyring, the OpenAPI export) the
process signs with a key of its own that dies with it, and says so in the
log: the routes are the same, and subscriptions made meanwhile renew
themselves against the next key (the UI kit sees the served key change).
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter

from ..env import _source
from ..secret_storage import KEYRING_FILE_ENV
from .models import DEFAULT_MAX_SUBSCRIPTIONS_PER_USER, SqlAlchemyPushSubscriptionStore
from .router import PushRouterConfig, create_push_router
from .sender import PushSender
from .subscriptions import PUSH_SERVICE_HOSTS
from .vapid import (
    VAPID_PRIVATE_KEY_ENV,
    VAPID_SUBJECT_ENV,
    VapidConfig,
    generate_vapid_keys,
    vapid_config_from_env,
)

logger = logging.getLogger(__name__)

VAPID_KEY_FILE_ENV = "WEB_PUSH_VAPID_KEY_FILE"
VAPID_KEY_FILE_NAME = "web-push-vapid.key"
PUBLIC_ORIGIN_ENV = "BROWSER_SESSION_PUBLIC_ORIGIN"
# The subject of a run on plain http (a local one): push services accept a
# contact address, never an http: URL.
LOCAL_VAPID_SUBJECT = "mailto:push@localhost.localdomain"


def vapid_key_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Where the installation's VAPID private key lives.

    ``WEB_PUSH_VAPID_KEY_FILE`` when set, else ``web-push-vapid.key`` beside
    ``DATA_ENCRYPTION_KEYRING_FILE``; ``None`` when neither is set.
    """

    source = _source(environ)
    explicit = source.get(VAPID_KEY_FILE_ENV, "").strip()
    if explicit:
        return Path(explicit)
    keyring = source.get(KEYRING_FILE_ENV, "").strip()
    return Path(keyring).parent / VAPID_KEY_FILE_NAME if keyring else None


def _subject(source: Mapping[str, str]) -> str:
    subject = source.get(VAPID_SUBJECT_ENV, "").strip()
    if subject:
        return subject
    origin = source.get(PUBLIC_ORIGIN_ENV, "").strip().rstrip("/")
    if origin.startswith("https://"):
        return origin
    return LOCAL_VAPID_SUBJECT


def _write_new_key(path: Path) -> None:
    """Create ``path`` with a new private key unless it exists (0600, fsynced).

    The key goes into a temporary file that is hard-linked into place, so a
    reader never sees a half-written key and of two starts at once only the
    first one's key is kept. The temporary name is unique per attempt
    (``mkstemp``, 0600), so one a killed start left behind never blocks the
    next start.
    """

    private_key, _public_key = generate_vapid_keys()
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(private_key + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        with contextlib.suppress(FileExistsError):
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def ensure_vapid_key_file(environ: Mapping[str, str] | None = None) -> bool:
    """Create the key file if the installation has no VAPID key yet.

    Call it once at the API's start, before the application is imported.
    Returns True when a key was created; an existing file is never touched,
    and a key in ``WEB_PUSH_VAPID_PRIVATE_KEY`` needs no file. Raises
    ``RuntimeError`` when no variable names a file or the file cannot be
    written: the start stops instead of signing with a key a restart loses.
    """

    source = _source(environ)
    if source.get(VAPID_PRIVATE_KEY_ENV, "").strip():
        return False
    path = vapid_key_path(source)
    if path is None:
        raise RuntimeError(
            f"{VAPID_KEY_FILE_ENV} or {KEYRING_FILE_ENV} names no file for the VAPID key"
        )
    if path.exists():
        return False
    if path.is_symlink():
        raise RuntimeError(f"{VAPID_KEY_FILE_ENV}: the VAPID key file is a link to nothing")
    try:
        _write_new_key(path)
    except OSError as error:
        raise RuntimeError(
            f"the VAPID key file could not be created ({error.strerror or type(error).__name__})"
        ) from None
    logger.info("Created the Web Push key of this installation")
    return True


def _read_key(path: Path) -> str | None:
    """The key in ``path``; ``None`` only when there is no file. An empty file
    is refused: it would otherwise sign with a new key on every start, which
    ``ensure_vapid_key_file`` (seeing the file) never repairs."""

    try:
        key = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        if path.is_symlink():
            raise RuntimeError(
                f"{VAPID_KEY_FILE_ENV}: the VAPID key file is a link to nothing"
            ) from None
        return None
    if not key:
        raise RuntimeError(f"{VAPID_KEY_FILE_ENV}: the VAPID key file is empty")
    return key


def vapid_config_for_installation(environ: Mapping[str, str] | None = None) -> VapidConfig:
    """The installation's VAPID config (see the module's docstring).

    Never ``None``: push is on for every installation. A malformed key, in
    the environment or the file, or an empty or unreadable key file, refuses
    to start with a message naming the variable and never the key; only an
    installation with no key file at all signs with a key of the process.
    """

    source = _source(environ)
    subject = _subject(source)
    if source.get(VAPID_PRIVATE_KEY_ENV, "").strip():
        configured = vapid_config_from_env({**source, VAPID_SUBJECT_ENV: subject})
        if configured is None:  # unreachable: the private key is set
            raise RuntimeError(f"{VAPID_PRIVATE_KEY_ENV} is required")
        return configured
    path = vapid_key_path(source)
    private_key = None
    if path is not None:
        try:
            private_key = _read_key(path)
        except (OSError, UnicodeDecodeError) as error:
            reason = getattr(error, "strerror", None) or type(error).__name__
            raise RuntimeError(
                f"{VAPID_KEY_FILE_ENV}: the VAPID key file cannot be read ({reason})"
            ) from None
    if private_key is None:
        logger.warning(
            "No Web Push key is provisioned (%s); notifications use a key of this "
            "process and stop reaching devices after a restart",
            VAPID_KEY_FILE_ENV,
        )
        private_key, _public_key = generate_vapid_keys()
    try:
        return VapidConfig(private_key=private_key, subject=subject)
    except ValueError as error:
        raise RuntimeError(f"{VAPID_KEY_FILE_ENV}: {error}") from None


@dataclass
class InstallationPush:
    """One installation's Web Push: its key, subscription store and sender.

    Build it with :func:`push_for_installation`; mount :meth:`router` under
    the API prefix and ``await aclose()`` at shutdown (it closes the sender's
    HTTP client).
    """

    vapid: VapidConfig
    store: SqlAlchemyPushSubscriptionStore[Any]
    sender: PushSender[Any]
    allowed_hosts: tuple[str, ...] = PUSH_SERVICE_HOSTS

    def router(
        self,
        get_current_user: Callable[..., Any],
        *,
        test_title: str = "Notifications are on",
        test_body: str = "This device will get notifications.",
        user_id: Callable[[Any], Any] = lambda user: user.id,
        prefix: str = "/push",
    ) -> APIRouter:
        """The kit's push routes (public key, subscribe, unsubscribe, test)."""

        return create_push_router(
            PushRouterConfig(
                vapid=self.vapid,
                store=self.store,
                get_current_user=get_current_user,
                user_id=user_id,
                allowed_hosts=self.allowed_hosts,
                sender=self.sender,
                test_title=test_title,
                test_body=test_body,
            ),
            prefix=prefix,
        )

    async def aclose(self) -> None:
        await self.sender.aclose()


def push_for_installation(
    sessions: Callable[[], Any],
    subscription_model: type[Any],
    *,
    vapid: VapidConfig | None = None,
    max_per_user: int = DEFAULT_MAX_SUBSCRIPTIONS_PER_USER,
    allowed_hosts: tuple[str, ...] = PUSH_SERVICE_HOSTS,
    environ: Mapping[str, str] | None = None,
) -> InstallationPush:
    """The installation's Web Push on ``subscription_model``'s table.

    ``sessions`` makes an ``AsyncSession`` (an ``async_sessionmaker``, or a
    callable a test can point elsewhere). ``vapid`` defaults to
    :func:`vapid_config_for_installation`.
    """

    config = vapid if vapid is not None else vapid_config_for_installation(environ)
    store: SqlAlchemyPushSubscriptionStore[Any] = SqlAlchemyPushSubscriptionStore(
        sessions, subscription_model, max_per_user=max_per_user
    )
    return InstallationPush(
        vapid=config,
        store=store,
        sender=PushSender(config, store, allowed_hosts=allowed_hosts),
        allowed_hosts=allowed_hosts,
    )


__all__ = [
    "LOCAL_VAPID_SUBJECT",
    "VAPID_KEY_FILE_ENV",
    "VAPID_KEY_FILE_NAME",
    "InstallationPush",
    "ensure_vapid_key_file",
    "push_for_installation",
    "vapid_config_for_installation",
    "vapid_key_path",
]
