"""Bearer credentials for machine agents: issue, authenticate, recheck, revoke.

Cheatinator's device agents (``chagt_…``) and Steaminator's farm agents
(``stagt_…``) hold the same kind of credential: a prefixed random secret
that leaves the backend once, in the response that issued it, and is stored
only as a keyed hash. Each app kept its own copy of the rules around that
secret; this module is the one copy.

The plaintext token is ``<prefix><32 url-safe random bytes>``. What the
database keeps is ``hash_secret(token, pepper, domain=...)``, the HMAC the
apps already store, so a credential issued by an app's own code before it
adopted this module still verifies here under the same domain and pepper.

The split of responsibilities:

* ``AgentCredentialPolicy`` is the app's configuration: the prefix, the hash
  domain, the pepper and its setting name, the token length cap, the
  lifetime rules, and whether authentication stamps ``last_used_at``.
* ``AgentCredentials`` applies the policy. It hashes, issues, decides whether
  a stored credential is active, expired or revoked, and revokes.
* The app keeps its rows and SQL. It gives ``authenticate`` a repository
  with one method, ``by_hash``, which returns the credential row and the
  subject it belongs to (the agent, the farm server) or ``None``. The
  repository's query is where the subject's own liveness belongs (an agent
  that is not deleted, a server that is active): the kit judges only the
  credential.

Nothing here commits. ``authenticate`` may set ``last_used_at`` on the row
it returns; the command or request that called it owns the transaction.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from types import EllipsisType
from typing import Protocol

from .datetimes import as_utc
from .ids import EntityId
from .security import generate_secret, hash_secret, require_pepper

DEFAULT_MAX_TOKEN_LENGTH = 128
# ``generate_secret`` appends 32 random bytes, URL-safe base64 without padding.
ISSUED_SECRET_LENGTH = 43


class AgentCredentialState(StrEnum):
    """What a stored credential is right now."""

    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


class AgentCredentialRow(Protocol):
    """The columns the kit reads and writes on an app's credential row."""

    @property
    def id(self) -> EntityId: ...

    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None


class AgentCredentialRepository[CredentialT: AgentCredentialRow, SubjectT](Protocol):
    """The one lookup an app implements: a credential and its subject by hash.

    The query must not filter on ``expires_at`` or ``revoked_at``; the kit
    decides those states. It should filter on the subject's own liveness
    (a deleted agent, an inactive server) so an orphaned credential is
    refused. Equality on the stored HMAC digest is safe as a lookup key:
    the digest reveals nothing about the token, and the token is never
    compared with anything the client controls.
    """

    def by_hash(
        self, token_hash: str
    ) -> Awaitable[tuple[CredentialT, SubjectT] | None]: ...


@dataclass(frozen=True, slots=True)
class IssuedAgentCredential:
    """A freshly issued credential: the plaintext, shown once, and its row values."""

    token: str = field(repr=False)
    token_hash: str = field(repr=False)
    prefix: str
    last4: str
    issued_at: datetime
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class AuthenticatedAgentCredential[CredentialT: AgentCredentialRow, SubjectT]:
    """An active credential and the subject it authenticates."""

    credential: CredentialT
    subject: SubjectT
    verified_at: datetime


@dataclass(frozen=True, slots=True)
class AgentCredentialPolicy:
    """How one app names, hashes and ages its agent credentials.

    prefix:        the plaintext's first characters (``chagt_``, ``stagt_``);
                   also the cheap first check on a presented token.
    hash_domain:   the ``hash_secret`` domain (``agent-credential-v1``,
                   ``farm-agent-credential-v1``). Changing it strands every
                   stored hash.
    pepper:        the HMAC key; ``pepper_name`` is its setting's name, used
                   in the startup error when it is too short.
    max_token_length:
                   a presented token longer than this is refused before it
                   is hashed; at least the prefix plus the 43 characters
                   ``issue`` appends, or the app would refuse its own tokens.
    default_lifetime:
                   how long a credential issued without an explicit lifetime
                   lives; ``None`` means it never expires.
    max_lifetime:  the longest lifetime ``issue`` accepts, ``None`` for no
                   cap. A request for "never" is beyond any cap.
    touch_last_used_on_verify:
                   whether ``authenticate`` stamps ``last_used_at`` on the row
                   it returns. Cheatinator stamps at authentication;
                   Steaminator stamps from the agent's commands instead.
    """

    prefix: str
    hash_domain: str
    pepper: str = field(repr=False)
    pepper_name: str
    max_token_length: int = DEFAULT_MAX_TOKEN_LENGTH
    default_lifetime: timedelta | None = None
    max_lifetime: timedelta | None = None
    touch_last_used_on_verify: bool = True

    def __post_init__(self) -> None:
        if not self.prefix:
            raise ValueError("An agent-credential prefix must not be empty")
        if "\0" in self.hash_domain:
            raise ValueError(
                "An agent-credential hash domain must not contain a NUL byte"
            )
        if not self.hash_domain.isascii():
            raise ValueError("An agent-credential hash domain must be ASCII")
        require_pepper(self.pepper, name=self.pepper_name)
        if self.max_token_length < len(self.prefix) + ISSUED_SECRET_LENGTH:
            raise ValueError(
                "max_token_length must leave room for the secret issue() appends: "
                f"at least {len(self.prefix) + ISSUED_SECRET_LENGTH} for prefix "
                f"{self.prefix!r}"
            )
        _require_positive_lifetime("default_lifetime", self.default_lifetime)
        _require_positive_lifetime("max_lifetime", self.max_lifetime)
        if (
            self.max_lifetime is not None
            and self.default_lifetime is not None
            and self.default_lifetime > self.max_lifetime
        ):
            raise ValueError("default_lifetime must not exceed max_lifetime")
        if self.max_lifetime is not None and self.default_lifetime is None:
            raise ValueError(
                "default_lifetime cannot be 'never' when max_lifetime caps lifetimes"
            )

    def hash(self, token: str) -> str:
        """The digest an app stores for ``token``."""

        return hash_secret(
            token,
            self.pepper,
            pepper_name=self.pepper_name,
            domain=self.hash_domain,
        )

    def looks_like_token(self, value: object) -> bool:
        """Whether ``value`` has the shape of this app's credential.

        Cheap and secret-free: a check to run before hashing, and the check a
        transport uses to decide whether a bearer value is an agent
        credential at all.
        """

        return (
            isinstance(value, str)
            and value.startswith(self.prefix)
            and len(value) <= self.max_token_length
            and value.strip() == value
        )


def _require_positive_lifetime(name: str, value: timedelta | None) -> None:
    if value is not None and value <= timedelta(0):
        raise ValueError(f"{name} must be a positive duration or None")


def _moment(now: datetime | None) -> datetime:
    # What the caller passes is stored (issued_at, expires_at, last_used_at,
    # revoked_at). SQLite keeps no offset, so a moment is normalized to UTC
    # before it is written; the instant does not change.
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    return now.astimezone(timezone.utc)


def credential_state(
    credential: AgentCredentialRow,
    *,
    now: datetime | None = None,
) -> AgentCredentialState:
    """Whether ``credential`` is active, expired or revoked at ``now``.

    A revocation wins over an expiry. A credential expires at the instant
    of ``expires_at``: at that moment it is already expired. A naive
    ``expires_at`` or ``revoked_at`` (SQLite) is read as UTC.
    """

    moment = _moment(now)
    if credential.revoked_at is not None:
        return AgentCredentialState.REVOKED
    if credential.expires_at is not None and as_utc(credential.expires_at) <= moment:
        return AgentCredentialState.EXPIRED
    return AgentCredentialState.ACTIVE


class AgentCredentials:
    """Issue, authenticate, recheck and revoke credentials under one policy."""

    def __init__(self, policy: AgentCredentialPolicy) -> None:
        self._policy = policy

    @property
    def policy(self) -> AgentCredentialPolicy:
        return self._policy

    def hash(self, token: str) -> str:
        return self._policy.hash(token)

    def looks_like_token(self, value: object) -> bool:
        return self._policy.looks_like_token(value)

    def issue(
        self,
        *,
        now: datetime | None = None,
        lifetime: timedelta | None | EllipsisType = ...,
    ) -> IssuedAgentCredential:
        """A new credential: plaintext, its hash, and the row values to store.

        ``lifetime`` defaults to the policy's ``default_lifetime``; ``None``
        asks for a credential that never expires. Either is refused with
        ``ValueError`` when it exceeds the policy's ``max_lifetime``.
        """

        policy = self._policy
        chosen = policy.default_lifetime if lifetime is ... else lifetime
        _require_positive_lifetime("lifetime", chosen)
        if policy.max_lifetime is not None and (
            chosen is None or chosen > policy.max_lifetime
        ):
            raise ValueError(
                f"An agent credential may live at most {policy.max_lifetime}"
            )
        issued_at = _moment(now)
        token = generate_secret(policy.prefix)
        return IssuedAgentCredential(
            token=token,
            token_hash=policy.hash(token),
            prefix=policy.prefix,
            last4=token[-4:],
            issued_at=issued_at,
            expires_at=None if chosen is None else issued_at + chosen,
        )

    async def authenticate[CredentialT: AgentCredentialRow, SubjectT](
        self,
        repository: AgentCredentialRepository[CredentialT, SubjectT],
        token: str,
        *,
        now: datetime | None = None,
    ) -> AuthenticatedAgentCredential[CredentialT, SubjectT] | None:
        """The active credential ``token`` presents, with its subject, or ``None``.

        ``None`` covers every refusal alike: a value that is not this app's
        token, an unknown token, an expired or revoked credential. The
        ``repository`` is not consulted for a value that fails
        ``looks_like_token``. When the policy says so, ``last_used_at`` on
        the returned row is set to ``now``; the caller commits.
        """

        if not self._policy.looks_like_token(token):
            return None
        moment = _moment(now)
        match = await repository.by_hash(self._policy.hash(token))
        if match is None:
            return None
        credential, subject = match
        if credential_state(credential, now=moment) is not AgentCredentialState.ACTIVE:
            return None
        if self._policy.touch_last_used_on_verify:
            credential.last_used_at = moment
        return AuthenticatedAgentCredential(
            credential=credential,
            subject=subject,
            verified_at=moment,
        )

    async def recheck[CredentialT: AgentCredentialRow, SubjectT](
        self,
        repository: AgentCredentialRepository[CredentialT, SubjectT],
        token: str,
        credential_id: EntityId,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Whether ``token`` still authenticates as the credential ``credential_id``.

        For a connection admitted earlier: a revocation, an expiry or a
        rotation since then answers ``False``. Follows the policy's
        ``last_used_at`` rule like ``authenticate``.
        """

        match = await self.authenticate(repository, token, now=now)
        return match is not None and match.credential.id == credential_id

    def revoke(
        self,
        credential: AgentCredentialRow,
        *,
        now: datetime | None = None,
        reason: str | None = None,
    ) -> bool:
        """Mark ``credential`` revoked at ``now``; ``False`` if it already was.

        A revocation is an event, so the first stamp stays. ``reason`` is
        written to ``revoked_reason``, which the row must then have.
        """

        if reason is not None and not hasattr(credential, "revoked_reason"):
            raise AttributeError(
                f"{type(credential).__name__} has no column 'revoked_reason'"
            )
        if credential.revoked_at is not None:
            return False
        credential.revoked_at = _moment(now)
        if reason is not None:
            setattr(credential, "revoked_reason", reason)
        return True

    def mark_used(
        self,
        credential: AgentCredentialRow,
        *,
        now: datetime | None = None,
    ) -> None:
        """Stamp ``last_used_at``, for apps that stamp from a command instead."""

        credential.last_used_at = _moment(now)


__all__ = [
    "DEFAULT_MAX_TOKEN_LENGTH",
    "ISSUED_SECRET_LENGTH",
    "AgentCredentialPolicy",
    "AgentCredentialRepository",
    "AgentCredentialRow",
    "AgentCredentialState",
    "AgentCredentials",
    "AuthenticatedAgentCredential",
    "IssuedAgentCredential",
    "credential_state",
]
