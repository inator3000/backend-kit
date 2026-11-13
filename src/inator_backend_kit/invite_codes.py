"""Invite codes: their format, how a typed code is read, and how it is stored.

A code reads ``<PREFIX>-XXXX-XXXX-XXXX``: the application's short name
(``invite_code_prefix``, ``"WI"`` unless it picks one, ``"THING"`` for
Thinginator) and 12 characters of a 32-letter alphabet without 0/O/1/I, 60
bits. A person may type it in any case, with or without the dashes, with
spaces, and with or without the prefix; :func:`invite_code_key` reduces each
spelling to the same key.

An invite model with a ``code_hint`` column (:class:`InviteCodeHintMixin`)
stores no code at all: its ``code`` column holds :func:`hash_invite_code`,
the SHA-256 of the key, and ``code_hint`` the key's last four characters, so
a list can tell invites apart. Redemption hashes what was typed and compares
hashes. A model without the column keeps the plaintext as before.

SHA-256 without a key, as API tokens are stored: the kit has no application
secret that outlives a JWT-secret rotation, and an invite is short-lived and
only admits a registration. :func:`hash_plaintext_invite_codes` converts the
rows of an existing table once, in the application's migration; the codes
already handed out keep redeeming, older shapes (``WI-XXXX-XX`` and the
mixed-case bootstrap invite) included.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any

import sqlalchemy as sa

INVITE_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
INVITE_CODE_GROUPS = 3
INVITE_CODE_GROUP_LENGTH = 4
INVITE_CODE_BODY_LENGTH = INVITE_CODE_GROUPS * INVITE_CODE_GROUP_LENGTH
DEFAULT_INVITE_CODE_PREFIX = "WI"
# The prefix of every code an older kit generated, whatever the application.
LEGACY_INVITE_CODE_PREFIX = "WI"
# ``WI-XXXX-XX``: the 30-bit codes of older kits.
_LEGACY_BODY_LENGTH = 6
INVITE_CODE_HINT_LENGTH = 4

_PREFIX_RE = re.compile(r"[A-Z]{2,8}")
_SEPARATORS_RE = re.compile(r"[\s\-]+")
_ALPHABET = frozenset(INVITE_CODE_ALPHABET)


def validated_invite_code_prefix(prefix: object) -> str:
    """The prefix, or ValueError: 2 to 8 capital letters A–Z."""

    if not isinstance(prefix, str) or not _PREFIX_RE.fullmatch(prefix):
        raise ValueError(
            f"invite_code_prefix={prefix!r} must be 2 to 8 capital letters A-Z, "
            "such as 'THING'"
        )
    return prefix


def generate_invite_code(prefix: str = DEFAULT_INVITE_CODE_PREFIX) -> str:
    """``THING-7HX9-AS3K-M2QD``: 12 characters of a 32-letter alphabet."""

    groups = (
        "".join(
            secrets.choice(INVITE_CODE_ALPHABET)
            for _ in range(INVITE_CODE_GROUP_LENGTH)
        )
        for _ in range(INVITE_CODE_GROUPS)
    )
    return f"{prefix}-" + "-".join(groups)


def _kit_body(compact: str, prefixes: tuple[str, ...]) -> str | None:
    for prefix in prefixes:
        if not compact.startswith(prefix):
            continue
        body = compact[len(prefix) :]
        # The old six letters only ever followed WI. Under another prefix
        # they would claim a prefixless twelve-letter body that begins with
        # it (ABCDEF234567 under ABCDEF), which is a different code.
        lengths = (
            (INVITE_CODE_BODY_LENGTH, _LEGACY_BODY_LENGTH)
            if prefix in (LEGACY_INVITE_CODE_PREFIX, "")
            else (INVITE_CODE_BODY_LENGTH,)
        )
        if len(body) in lengths and _ALPHABET.issuperset(body):
            return body
    return None


def invite_code_key(typed: str, prefix: str = DEFAULT_INVITE_CODE_PREFIX) -> str:
    """The one spelling of the code a person meant.

    A code with the kit's shape — this application's prefix, the legacy
    ``WI`` prefix or none, then 12 letters of the alphabet, or the old 6
    after ``WI`` or none, in any case and with any dashes and spaces —
    reduces to its letters in capitals. Anything else (the bootstrap invite of older kits, a code an
    application inserted itself) is case-sensitive and only loses its
    surrounding whitespace; it is marked so it can never equal a kit key.
    """

    stripped = typed.strip()
    compact = _SEPARATORS_RE.sub("", stripped).upper()
    prefixes = tuple(dict.fromkeys((prefix, LEGACY_INVITE_CODE_PREFIX, "")))
    body = _kit_body(compact, prefixes)
    if body is not None:
        return body
    return f"raw:{stripped}"


def hash_invite_code(typed: str, prefix: str = DEFAULT_INVITE_CODE_PREFIX) -> str:
    """What a hashed invite table stores for the code: 64 hex characters."""

    return hashlib.sha256(invite_code_key(typed, prefix).encode()).hexdigest()


def invite_code_hint(typed: str, prefix: str = DEFAULT_INVITE_CODE_PREFIX) -> str:
    """The last four characters of the key, which a list may show."""

    key = invite_code_key(typed, prefix)
    if key.startswith("raw:"):
        key = key[len("raw:") :]
    return key[-INVITE_CODE_HINT_LENGTH:]


def plaintext_invite_code_candidates(
    typed: str, prefix: str = DEFAULT_INVITE_CODE_PREFIX
) -> tuple[str, ...]:
    """The stored spellings a typed code may match in a plaintext table.

    A kit-shaped code was stored with its dashes, in capitals, under this
    application's prefix or the legacy one; any other code exactly as typed
    (without surrounding whitespace). The code as typed is always a
    candidate too, so a code an application inserted itself matches exactly
    as before.
    """

    stripped = typed.strip()
    key = invite_code_key(typed, prefix)
    if key.startswith("raw:"):
        return (stripped,)
    if len(key) == _LEGACY_BODY_LENGTH:
        spellings = (f"{LEGACY_INVITE_CODE_PREFIX}-{key[:4]}-{key[4:]}",)
    else:
        grouped = "-".join(
            key[start : start + INVITE_CODE_GROUP_LENGTH]
            for start in range(0, INVITE_CODE_BODY_LENGTH, INVITE_CODE_GROUP_LENGTH)
        )
        spellings = (f"{prefix}-{grouped}", f"{LEGACY_INVITE_CODE_PREFIX}-{grouped}")
    return tuple(dict.fromkeys((*spellings, stripped)))


def stores_invite_hash(invite_model: type) -> bool:
    """Whether the model stores hashes rather than codes (has ``code_hint``)."""

    return hasattr(invite_model, "code_hint")


def hash_plaintext_invite_codes(
    connection: Any,
    *,
    table: str = "invite_codes",
    prefix: str = DEFAULT_INVITE_CODE_PREFIX,
) -> int:
    """Replace every plaintext code in ``table`` with its hash, in place.

    For an Alembic revision, after it added the ``code_hint`` column::

        op.add_column("invite_codes", sa.Column("code_hint", sa.String(8)))
        hash_plaintext_invite_codes(op.get_bind(), prefix="THING")

    A row whose ``code_hint`` is still NULL holds a plaintext code; it gets
    the code's hash and hint, so an unused code keeps redeeming however it
    is typed. Redeemed and revoked rows are converted too: the table keeps
    no code. Runs on the migration's synchronous connection and returns the
    number of rows converted. Running it again converts nothing.
    """

    validated_invite_code_prefix(prefix)
    invites = sa.Table(table, sa.MetaData(), autoload_with=connection)
    columns = invites.c
    rows = connection.execute(
        sa.select(columns.id, columns.code).where(columns.code_hint.is_(None))
    ).all()
    for row in rows:
        connection.execute(
            sa.update(invites)
            .where(columns.id == row.id)
            .values(
                code=hash_invite_code(row.code, prefix),
                code_hint=invite_code_hint(row.code, prefix),
            )
        )
    return len(rows)
