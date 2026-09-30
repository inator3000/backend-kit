"""Agent credentials: the stored-hash contract and the credential lifecycle."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from inator_backend_kit import (
    ISSUED_SECRET_LENGTH,
    AgentCredentialPolicy,
    AgentCredentials,
    AgentCredentialState,
    credential_state,
)

PEPPER = "agent-credential-pepper-0123456789abcdef"
NOW = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)


# --- the applications' own algorithms, copied verbatim as oracles -----------
#
# cheatinator3000 backend/app/infrastructure/security/tokens.py and
# agent_credentials.py (main, 2026-09-30). Every credential in its database
# was hashed by this code; the kit must produce the same digest.


def _cheatinator_hash_secret(secret: str, pepper: str, *, domain: str) -> str:
    key = pepper.encode("utf-8")
    message = domain.encode("ascii") + b"\0" + secret.encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def _cheatinator_issue(pepper: str) -> tuple[str, str]:
    token = f"chagt_{secrets.token_urlsafe(32)}"
    return token, _cheatinator_hash_secret(token, pepper, domain="agent-credential-v1")


# steaminator3000 backend/app/infrastructure/farm/agent_credentials.py
# (master, 2026-09-30): same HMAC, its own prefix and domain.


def _steaminator_issue(pepper: str) -> tuple[str, str]:
    token = f"stagt_{secrets.token_urlsafe(32)}"
    return token, _cheatinator_hash_secret(
        token, pepper, domain="farm-agent-credential-v1"
    )


CHEATINATOR = AgentCredentialPolicy(
    prefix="chagt_",
    hash_domain="agent-credential-v1",
    pepper=PEPPER,
    pepper_name="AGENT_CREDENTIAL_PEPPER",
    default_lifetime=timedelta(days=365),
    max_lifetime=timedelta(days=3650),
)
STEAMINATOR = AgentCredentialPolicy(
    prefix="stagt_",
    hash_domain="farm-agent-credential-v1",
    pepper=PEPPER,
    pepper_name="AGENT_CREDENTIAL_PEPPER",
    touch_last_used_on_verify=False,
)


# --- an in-memory stand-in for the app's rows and repository ----------------


@dataclass
class Credential:
    id: UUID = field(default_factory=uuid4)
    expires_at: datetime | None = None
    revoked_at: datetime | None = None
    last_used_at: datetime | None = None


@dataclass
class CredentialWithReason(Credential):
    revoked_reason: str | None = None


@dataclass(frozen=True)
class Agent:
    name: str


class MemoryRepository:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[Credential, Agent]] = {}
        self.lookups: list[str] = []

    def store(
        self, token_hash: str, credential: Credential, agent: Agent
    ) -> Credential:
        self.rows[token_hash] = (credential, agent)
        return credential

    async def by_hash(self, token_hash: str) -> tuple[Credential, Agent] | None:
        self.lookups.append(token_hash)
        return self.rows.get(token_hash)


@pytest.fixture
def repository() -> MemoryRepository:
    return MemoryRepository()


# --- compatibility with the hashes the applications already store -----------


@pytest.mark.asyncio
async def test_a_credential_cheatinator_issued_authenticates_through_the_kit(
    repository: MemoryRepository,
) -> None:
    token, stored_hash = _cheatinator_issue(PEPPER)
    row = repository.store(stored_hash, Credential(), Agent("deck"))

    match = await AgentCredentials(CHEATINATOR).authenticate(repository, token, now=NOW)

    assert match is not None
    assert match.credential is row
    assert match.subject == Agent("deck")


@pytest.mark.asyncio
async def test_a_credential_steaminator_issued_authenticates_through_the_kit(
    repository: MemoryRepository,
) -> None:
    token, stored_hash = _steaminator_issue(PEPPER)
    row = repository.store(stored_hash, Credential(), Agent("farm-1"))

    match = await AgentCredentials(STEAMINATOR).authenticate(repository, token, now=NOW)

    assert match is not None
    assert match.credential is row


def test_a_kit_issued_credential_hashes_as_the_applications_would() -> None:
    issued = AgentCredentials(CHEATINATOR).issue(now=NOW)
    assert issued.token_hash == _cheatinator_hash_secret(
        issued.token, PEPPER, domain="agent-credential-v1"
    )

    issued = AgentCredentials(STEAMINATOR).issue(now=NOW)
    assert issued.token_hash == _cheatinator_hash_secret(
        issued.token, PEPPER, domain="farm-agent-credential-v1"
    )


@pytest.mark.asyncio
async def test_the_two_applications_credentials_do_not_verify_as_each_other(
    repository: MemoryRepository,
) -> None:
    # One pepper, two domains: a leaked cheatinator table is no use against
    # steaminator even when the token were reformatted to its prefix.
    token = f"stagt_{secrets.token_urlsafe(32)}"
    repository.store(CHEATINATOR.hash(token), Credential(), Agent("x"))

    assert (
        await AgentCredentials(STEAMINATOR).authenticate(repository, token, now=NOW)
        is None
    )


# --- issuing ------------------------------------------------------------------


def test_issue_returns_the_plaintext_once_and_the_row_values() -> None:
    issued = AgentCredentials(CHEATINATOR).issue(now=NOW, lifetime=timedelta(days=30))

    assert issued.token.startswith("chagt_")
    assert issued.prefix == "chagt_"
    assert issued.last4 == issued.token[-4:]
    assert issued.token_hash == CHEATINATOR.hash(issued.token)
    assert issued.issued_at == NOW
    assert issued.expires_at == NOW + timedelta(days=30)
    assert issued.token not in repr(issued)
    assert issued.token_hash not in repr(issued)


def test_two_issues_never_share_a_secret() -> None:
    credentials = AgentCredentials(STEAMINATOR)
    assert credentials.issue().token != credentials.issue().token


def test_issue_uses_the_policy_lifetime_by_default() -> None:
    assert AgentCredentials(CHEATINATOR).issue(now=NOW).expires_at == NOW + timedelta(
        days=365
    )
    assert AgentCredentials(STEAMINATOR).issue(now=NOW).expires_at is None


def test_issue_refuses_a_lifetime_beyond_the_policy_cap() -> None:
    credentials = AgentCredentials(CHEATINATOR)

    with pytest.raises(ValueError, match="at most"):
        credentials.issue(now=NOW, lifetime=timedelta(days=3651))
    with pytest.raises(ValueError, match="at most"):
        credentials.issue(now=NOW, lifetime=None)
    assert credentials.issue(
        now=NOW, lifetime=timedelta(days=3650)
    ).expires_at == NOW + timedelta(days=3650)


def test_an_uncapped_policy_issues_credentials_that_never_expire() -> None:
    issued = AgentCredentials(STEAMINATOR).issue(now=NOW, lifetime=None)
    assert issued.expires_at is None


@pytest.mark.parametrize("lifetime", [timedelta(0), timedelta(seconds=-1)])
def test_issue_refuses_a_lifetime_that_is_not_positive(lifetime: timedelta) -> None:
    with pytest.raises(ValueError, match="positive"):
        AgentCredentials(STEAMINATOR).issue(now=NOW, lifetime=lifetime)


# --- authenticating -----------------------------------------------------------


async def _issued(
    credentials: AgentCredentials,
    repository: MemoryRepository,
    *,
    expires_at: datetime | None = None,
    row_type: type[Credential] = Credential,
) -> tuple[str, Credential]:
    issued = credentials.issue(now=NOW)
    row = repository.store(
        issued.token_hash, row_type(expires_at=expires_at), Agent("deck")
    )
    return issued.token, row


@pytest.mark.asyncio
async def test_an_unknown_token_of_the_right_shape_is_refused(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    await _issued(credentials, repository)

    assert (
        await credentials.authenticate(repository, credentials.issue().token, now=NOW)
        is None
    )


@pytest.mark.parametrize(
    "presented",
    [
        "stagt_" + "a" * 43,  # another app's prefix
        "CHAGT_" + "a" * 43,  # case matters
        "chagt_" + "a" * 123,  # 129 characters
        " chagt_" + "a" * 43,  # surrounding whitespace
        "chagt_" + "a" * 43 + "\n",
        "",
    ],
)
@pytest.mark.asyncio
async def test_a_value_that_is_not_this_apps_token_is_refused_without_a_lookup(
    repository: MemoryRepository, presented: str
) -> None:
    credentials = AgentCredentials(CHEATINATOR)

    assert await credentials.authenticate(repository, presented, now=NOW) is None
    assert repository.lookups == []
    assert credentials.looks_like_token(presented) is False


@pytest.mark.asyncio
async def test_a_token_at_the_length_cap_is_still_looked_up(
    repository: MemoryRepository,
) -> None:
    presented = "chagt_" + "a" * 122
    assert len(presented) == 128

    await AgentCredentials(CHEATINATOR).authenticate(repository, presented, now=NOW)

    assert repository.lookups == [CHEATINATOR.hash(presented)]


@pytest.mark.asyncio
async def test_an_expired_credential_is_refused_from_the_expiry_instant_on(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(
        credentials, repository, expires_at=NOW + timedelta(hours=1)
    )

    assert await credentials.authenticate(repository, token, now=NOW) is not None
    assert (
        await credentials.authenticate(
            repository, token, now=NOW + timedelta(hours=1) - timedelta(microseconds=1)
        )
        is not None
    )
    assert (
        await credentials.authenticate(repository, token, now=NOW + timedelta(hours=1))
        is None
    )
    assert (
        credential_state(row, now=NOW + timedelta(hours=1))
        is AgentCredentialState.EXPIRED
    )


@pytest.mark.asyncio
async def test_a_naive_stored_expiry_is_read_as_utc(
    repository: MemoryRepository,
) -> None:
    # SQLite hands back naive datetimes; PostgreSQL hands back aware ones.
    credentials = AgentCredentials(CHEATINATOR)
    token, _ = await _issued(
        credentials,
        repository,
        expires_at=(NOW + timedelta(hours=1)).replace(tzinfo=None),
    )

    assert await credentials.authenticate(repository, token, now=NOW) is not None
    assert (
        await credentials.authenticate(repository, token, now=NOW + timedelta(hours=2))
        is None
    )


@pytest.mark.asyncio
async def test_a_revoked_credential_is_refused(repository: MemoryRepository) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(credentials, repository)
    assert await credentials.authenticate(repository, token, now=NOW) is not None

    assert credentials.revoke(row, now=NOW) is True

    assert (
        await credentials.authenticate(
            repository, token, now=NOW + timedelta(seconds=1)
        )
        is None
    )
    assert credential_state(row, now=NOW) is AgentCredentialState.REVOKED


@pytest.mark.asyncio
async def test_authentication_stamps_last_used_when_the_policy_says_so(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(credentials, repository)

    match = await credentials.authenticate(repository, token, now=NOW)

    assert match is not None
    assert row.last_used_at == NOW
    assert match.verified_at == NOW


@pytest.mark.asyncio
async def test_authentication_leaves_last_used_alone_when_the_policy_says_so(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(STEAMINATOR)
    token, row = await _issued(credentials, repository)

    assert await credentials.authenticate(repository, token, now=NOW) is not None

    assert row.last_used_at is None
    credentials.mark_used(row, now=NOW)
    assert row.last_used_at == NOW


@pytest.mark.asyncio
async def test_a_refused_credential_is_never_stamped(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(credentials, repository, expires_at=NOW)

    assert await credentials.authenticate(repository, token, now=NOW) is None

    assert row.last_used_at is None


@pytest.mark.asyncio
async def test_authentication_defaults_to_the_current_time(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    live, _ = await _issued(
        credentials,
        repository,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    stale, _ = await _issued(
        credentials,
        repository,
        expires_at=datetime.now(timezone.utc) - timedelta(days=1),
    )

    assert await credentials.authenticate(repository, live) is not None
    assert await credentials.authenticate(repository, stale) is None


@pytest.mark.asyncio
async def test_a_naive_now_is_refused(repository: MemoryRepository) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, _ = await _issued(credentials, repository)

    with pytest.raises(ValueError, match="aware"):
        await credentials.authenticate(repository, token, now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="aware"):
        credentials.issue(now=NOW.replace(tzinfo=None))


@pytest.mark.asyncio
async def test_moments_are_stored_in_utc_whatever_offset_the_caller_used(
    repository: MemoryRepository,
) -> None:
    # SQLite drops the offset on write and the value comes back as UTC, so a
    # stamp carrying +03:00 would move by three hours on the way through.
    kyiv = timezone(timedelta(hours=3))
    local_now = NOW.astimezone(kyiv)
    credentials = AgentCredentials(CHEATINATOR)

    issued = credentials.issue(now=local_now, lifetime=timedelta(days=1))
    assert issued.issued_at == NOW
    assert issued.issued_at.utcoffset() == timedelta(0)
    assert issued.expires_at is not None
    assert issued.expires_at.utcoffset() == timedelta(0)

    row = repository.store(issued.token_hash, Credential(), Agent("deck"))
    assert (
        await credentials.authenticate(repository, issued.token, now=local_now)
        is not None
    )
    assert row.last_used_at is not None
    assert row.last_used_at.utcoffset() == timedelta(0)

    credentials.revoke(row, now=local_now)
    assert row.revoked_at is not None
    assert row.revoked_at.utcoffset() == timedelta(0)
    credentials.mark_used(row, now=local_now)
    assert row.last_used_at.utcoffset() == timedelta(0)


# --- rechecking a live connection --------------------------------------------


@pytest.mark.asyncio
async def test_recheck_confirms_the_credential_the_connection_was_admitted_with(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(credentials, repository)

    assert await credentials.recheck(repository, token, row.id, now=NOW) is True


@pytest.mark.asyncio
async def test_recheck_fails_once_the_credential_is_revoked(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(credentials, repository)
    credentials.revoke(row, now=NOW)

    assert await credentials.recheck(repository, token, row.id, now=NOW) is False


@pytest.mark.asyncio
async def test_recheck_fails_once_the_credential_has_expired(
    repository: MemoryRepository,
) -> None:
    credentials = AgentCredentials(CHEATINATOR)
    token, row = await _issued(
        credentials, repository, expires_at=NOW + timedelta(minutes=5)
    )

    assert await credentials.recheck(repository, token, row.id, now=NOW) is True
    assert (
        await credentials.recheck(
            repository, token, row.id, now=NOW + timedelta(minutes=5)
        )
        is False
    )


@pytest.mark.asyncio
async def test_recheck_fails_when_the_token_now_maps_to_another_credential(
    repository: MemoryRepository,
) -> None:
    # The connection was admitted with one credential; the presented token
    # now resolves to a different row (a re-issue under the same secret is
    # impossible, but a bug that mixes rows up must not pass as "still valid").
    credentials = AgentCredentials(CHEATINATOR)
    token, _ = await _issued(credentials, repository)

    assert await credentials.recheck(repository, token, uuid4(), now=NOW) is False


# --- revoking -----------------------------------------------------------------


def test_revoke_keeps_the_first_revocation() -> None:
    credentials = AgentCredentials(STEAMINATOR)
    row = Credential()

    assert credentials.revoke(row, now=NOW) is True
    assert credentials.revoke(row, now=NOW + timedelta(days=1)) is False

    assert row.revoked_at == NOW


def test_revoke_records_a_reason_on_rows_that_keep_one() -> None:
    row = CredentialWithReason()

    AgentCredentials(STEAMINATOR).revoke(row, now=NOW, reason="rotated")

    assert row.revoked_at == NOW
    assert row.revoked_reason == "rotated"


def test_revoke_with_a_reason_refuses_a_row_without_the_column() -> None:
    row = Credential()

    with pytest.raises(AttributeError, match="revoked_reason"):
        AgentCredentials(STEAMINATOR).revoke(row, now=NOW, reason="rotated")

    assert row.revoked_at is None


def test_revoke_defaults_to_the_current_time() -> None:
    row = Credential()
    before = datetime.now(timezone.utc)

    AgentCredentials(STEAMINATOR).revoke(row)

    assert row.revoked_at is not None
    assert before <= row.revoked_at <= datetime.now(timezone.utc)


def test_a_revocation_wins_over_an_expiry() -> None:
    row = Credential(
        expires_at=NOW - timedelta(days=1), revoked_at=NOW - timedelta(days=2)
    )

    assert credential_state(row, now=NOW) is AgentCredentialState.REVOKED


# --- the policy ---------------------------------------------------------------


def test_the_policy_refuses_a_short_pepper_by_its_setting_name() -> None:
    with pytest.raises(RuntimeError, match="FARM_PEPPER must be configured"):
        AgentCredentialPolicy(
            prefix="stagt_", hash_domain="d", pepper="x" * 31, pepper_name="FARM_PEPPER"
        )


def test_the_policy_never_shows_the_pepper() -> None:
    assert PEPPER not in repr(CHEATINATOR)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"prefix": ""}, "prefix"),
        ({"hash_domain": "a\0b"}, "NUL"),
        ({"max_token_length": 6}, "room for the secret"),
        ({"max_token_length": len("chagt_") + 42}, "room for the secret"),
        ({"hash_domain": "агент-v1"}, "ASCII"),
        ({"default_lifetime": timedelta(0)}, "positive"),
        ({"max_lifetime": timedelta(days=-1)}, "positive"),
        (
            {"default_lifetime": timedelta(days=2), "max_lifetime": timedelta(days=1)},
            "exceed",
        ),
        ({"default_lifetime": None, "max_lifetime": timedelta(days=1)}, "never"),
    ],
)
def test_the_policy_refuses_settings_that_cannot_work(
    changes: dict, message: str
) -> None:
    settings = {
        "prefix": "chagt_",
        "hash_domain": "agent-credential-v1",
        "pepper": PEPPER,
        "pepper_name": "AGENT_CREDENTIAL_PEPPER",
    }
    with pytest.raises(ValueError, match=message):
        AgentCredentialPolicy(**{**settings, **changes})


@pytest.mark.asyncio
async def test_the_tightest_length_cap_still_admits_the_tokens_the_app_issues(
    repository: MemoryRepository,
) -> None:
    policy = AgentCredentialPolicy(
        prefix="chagt_",
        hash_domain="agent-credential-v1",
        pepper=PEPPER,
        pepper_name="AGENT_CREDENTIAL_PEPPER",
        max_token_length=len("chagt_") + ISSUED_SECRET_LENGTH,
    )
    credentials = AgentCredentials(policy)
    issued = credentials.issue(now=NOW)
    repository.store(issued.token_hash, Credential(), Agent("deck"))

    assert len(issued.token) == policy.max_token_length
    assert await credentials.authenticate(repository, issued.token, now=NOW) is not None


def test_the_service_exposes_its_policy_and_hashes_with_it() -> None:
    credentials = AgentCredentials(STEAMINATOR)

    assert credentials.policy is STEAMINATOR
    assert credentials.hash("stagt_x") == STEAMINATOR.hash("stagt_x")
    assert credentials.looks_like_token("stagt_x") is True
