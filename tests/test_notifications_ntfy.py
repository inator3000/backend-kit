"""The ntfy channel as a user meets it: the topic URL and access token they
set in Settings → Notifications, what reaches that topic, and what happens
when the server is down, refuses, or points into the backend's own network.

Nothing dials out: a fake ntfy server on 127.0.0.1 records each publish, and
the senders here accept loopback only because the test policy names it.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from inator_backend_kit.ids import uuid7
from inator_backend_kit.notifications import (
    MAX_NTFY_URL_LENGTH,
    Channel,
    DeliveryWorker,
    EventRegistry,
    NotificationEvent,
    NotificationSettingsMixin,
    Notifier,
    NtfySender,
)
from inator_backend_kit.outbound_targets import OutboundTargetPolicy, parse_networks
from inator_backend_kit.secret_columns import EncryptedText
from inator_backend_kit.secret_storage import Keyring, SecretStorageFormat
from inator_backend_kit.testing import sqlite_test_engine

from tests.test_notifications import (
    T0,
    TABLES,
    NotificationDelivery,
    a_user,
    app_for,
    client,
    db,  # noqa: F401  (fixture)
    tell,
)

EVENTS = EventRegistry(
    [
        NotificationEvent(
            "maintenance.due",
            "Maintenance due",
            defaults={Channel.INBOX: True, Channel.NTFY: True},
        ),
    ]
)
LOOPBACK = OutboundTargetPolicy(allowed_networks=parse_networks("127.0.0.0/8"))


@dataclass
class FakeNtfy:
    """A local ntfy server: answers each publish with the next status
    (default 200) and keeps what it was sent."""

    statuses: list[int] = field(default_factory=list)
    received: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""
    port: int = 0
    connections: int = 0


@pytest.fixture
def ntfy_server() -> Iterator[FakeNtfy]:
    fake = FakeNtfy()

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            fake.connections += 1
            super().setup()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            fake.received.append(
                {
                    "path": self.path,
                    "host": self.headers.get("Host"),
                    "authorization": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(length) or b"{}"),
                }
            )
            status = fake.statuses.pop(0) if fake.statuses else 200
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id":"x"}')

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.port = server.server_address[1]
    fake.url = f"http://127.0.0.1:{fake.port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def direct() -> httpx.AsyncClient:
    """A client that ignores this host's proxy variables: the fake is local."""

    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(), follow_redirects=False)


def sender(**options: Any) -> NtfySender:
    options.setdefault("policy", LOOPBACK)
    options.setdefault("public_origin", "https://things.example")
    return NtfySender(client=direct(), **options)


def notifier() -> Notifier:
    return Notifier(EVENTS, TABLES, available=(Channel.INBOX, Channel.NTFY))


async def rows(sessions) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(sa.select(NotificationDelivery))).scalars())


async def set_ntfy(sessions, n: Notifier, s: NtfySender, user: UUID, **ntfy: Any) -> httpx.Response:
    async with client(app_for(sessions, n, ntfy=s), user) as http:
        return await http.put("/notifications/preferences", json={"ntfy": ntfy})


# -- what a user may set ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://ntfy.sh/my-topic",  # plain http to the internet
        "https://ntfy.sh",  # no topic
        "https://ntfy.sh/",
        "https://ntfy.sh/my topic",
        "https://ntfy.sh/my-topic?auth=x",
        "https://user:pass@ntfy.sh/my-topic",
        "https://ntfy.sh/my-topic#x",
        "ftp://ntfy.sh/my-topic",
        "https://127.0.0.1/my-topic",  # loopback
        "https://10.0.0.5/my-topic",  # the LAN behind the backend
        "https://169.254.169.254/latest",  # cloud metadata
        "https://[::1]/my-topic",
        "https://localhost/my-topic",
        "https://ntfy.sh/" + "a" * MAX_NTFY_URL_LENGTH,
    ],
)
async def test_a_url_that_is_not_a_public_https_topic_is_refused_and_not_kept(db, url) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    answer = await set_ntfy(db, n, NtfySender(), me, url=url, token="tk_mine")
    assert answer.status_code == 400
    assert answer.json()["detail"]["code"] == "notification.invalid_ntfy"
    assert "tk_mine" not in answer.text
    async with client(app_for(db, n, ntfy=NtfySender()), me) as http:
        assert (await http.get("/notifications/preferences")).json()["ntfy"] == {
            "url": None,
            "token_set": False,
        }


@pytest.mark.asyncio
async def test_the_token_is_kept_on_the_server_and_never_answered(db) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    s = NtfySender()
    saved = await set_ntfy(db, n, s, me, url="https://ntfy.example.com/things", token="tk_secret")
    assert saved.status_code == 200, saved.text
    assert saved.json()["ntfy"] == {"url": "https://ntfy.example.com/things", "token_set": True}
    assert "tk_secret" not in saved.text
    async with client(app_for(db, n, ntfy=s), me) as http:
        shown = await http.get("/notifications/preferences")
        assert "tk_secret" not in shown.text and shown.json()["ntfy"]["token_set"] is True
        # Saving the rest of the page leaves the topic and its token alone.
        kept = await http.put("/notifications/preferences", json={"events": {}})
        assert kept.json()["ntfy"] == {"url": "https://ntfy.example.com/things", "token_set": True}
        # Another topic on the same server keeps the token; null removes it.
        moved = await http.put(
            "/notifications/preferences", json={"ntfy": {"url": "https://ntfy.example.com/other"}}
        )
        assert moved.json()["ntfy"]["token_set"] is True
        removed = await http.put(
            "/notifications/preferences",
            json={"ntfy": {"url": "https://ntfy.example.com/other", "token": None}},
        )
        assert removed.json()["ntfy"] == {"url": "https://ntfy.example.com/other", "token_set": False}


@pytest.mark.asyncio
async def test_a_topic_on_another_server_does_not_take_the_old_servers_token(db) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    s = NtfySender()
    await set_ntfy(db, n, s, me, url="https://ntfy.example.com/things", token="tk_secret")
    moved = await set_ntfy(db, n, s, me, url="https://ntfy.sh/my-random-topic")
    assert moved.json()["ntfy"] == {"url": "https://ntfy.sh/my-random-topic", "token_set": False}
    cleared = await set_ntfy(db, n, s, me, url=None)
    assert cleared.json()["ntfy"] == {"url": None, "token_set": False}


@pytest.mark.asyncio
async def test_ntfy_settings_are_absent_where_the_application_has_no_ntfy(db) -> None:  # noqa: F811
    me = await a_user(db)
    async with client(app_for(db, Notifier(EVENTS, TABLES)), me) as http:
        assert (await http.get("/notifications/preferences")).json()["ntfy"] is None
        refused = await http.put(
            "/notifications/preferences", json={"ntfy": {"url": "https://ntfy.sh/my-topic"}}
        )
        assert refused.json()["detail"]["code"] == "notification.invalid_ntfy"


# -- delivery -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_user_is_told_on_their_own_topic_with_their_own_token(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    s = sender()
    assert (await set_ntfy(db, n, s, me, url=f"{ntfy_server.url}/mine", token="tk_me")).status_code == 200
    await set_ntfy(db, n, s, other, url=f"{ntfy_server.url}/base/theirs")
    await tell(db, n, me, "due:1", title="Change the filter", body="Water filter · Kitchen", url="/things/7")
    await tell(db, n, other, "due:1", title="Descale")
    worker = DeliveryWorker(n, db, ntfy=s)
    assert await worker.run_once(T0) == 2
    assert await worker.run_once(T0 + timedelta(minutes=5)) == 0
    by_topic = {sent["body"]["topic"]: sent for sent in ntfy_server.received}
    assert set(by_topic) == {"mine", "theirs"}
    mine, theirs = by_topic["mine"], by_topic["theirs"]
    assert (mine["path"], mine["authorization"]) == ("/", "Bearer tk_me")
    assert (mine["body"]["title"], mine["body"]["message"]) == ("Change the filter", "Water filter · Kitchen")
    assert mine["body"]["click"] == "https://things.example/things/7"
    assert (theirs["path"], theirs["authorization"]) == ("/base/", None)
    assert theirs["body"]["message"] == "Descale" and "click" not in theirs["body"]
    assert {(row.channel, row.status) for row in await rows(db)} == {("ntfy", "sent")}


@pytest.mark.asyncio
async def test_a_user_without_a_topic_gets_no_ntfy_at_all(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    await tell(db, n, me, "due:1")
    await DeliveryWorker(n, db, ntfy=sender()).run_once(T0)
    assert ntfy_server.received == []
    assert [row.channel for row in await rows(db)] == []
    async with db() as session:
        assert await n.channels_for(session, me, "maintenance.due") == {Channel.INBOX}


@pytest.mark.asyncio
async def test_a_topic_removed_after_queueing_is_skipped(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    s = sender()
    await set_ntfy(db, n, s, me, url=f"{ntfy_server.url}/mine")
    await tell(db, n, me, "due:1")
    await set_ntfy(db, n, s, me, url=None)
    assert await DeliveryWorker(n, db, ntfy=s).run_once(T0) == 1
    assert ntfy_server.received == []
    [row] = await rows(db)
    assert row.status == "skipped"


@pytest.mark.asyncio
async def test_a_server_that_is_down_is_tried_again_and_then_given_up(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    s = sender()
    await set_ntfy(db, n, s, me, url=f"{ntfy_server.url}/mine")
    await tell(db, n, me, "due:1")
    ntfy_server.statuses = [503, 429, 503]
    worker = DeliveryWorker(n, db, ntfy=s, max_attempts=3, backoff=lambda _: 60.0)
    at = T0
    for _ in range(3):
        assert await worker.run_once(at) == 0
        at += timedelta(seconds=61)
    assert len(ntfy_server.received) == 3
    [row] = await rows(db)
    assert (row.status, row.attempt_count, row.last_error) == ("failed", 3, "ntfy answered 503")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 302])
async def test_a_refusal_or_a_redirect_is_not_followed_or_retried_and_names_no_secret(
    db, ntfy_server, status  # noqa: F811
) -> None:
    n = notifier()
    me = await a_user(db)
    s = sender()
    await set_ntfy(db, n, s, me, url=f"{ntfy_server.url}/secret-topic", token="tk_secret")
    await tell(db, n, me, "due:1")
    ntfy_server.statuses = [status]
    worker = DeliveryWorker(n, db, ntfy=s)
    assert await worker.run_once(T0) == 1
    assert await worker.run_once(T0 + timedelta(hours=2)) == 0
    assert len(ntfy_server.received) == 1
    [row] = await rows(db)
    assert row.status == "failed" and str(status) in row.last_error
    assert "tk_secret" not in row.last_error and "secret-topic" not in row.last_error


@pytest.mark.asyncio
async def test_an_unreachable_server_is_retried(db) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    s = sender()
    await set_ntfy(db, n, s, me, url="http://127.0.0.1:9/mine")
    await tell(db, n, me, "due:1")
    assert await DeliveryWorker(n, db, ntfy=s, backoff=lambda _: 60.0).run_once(T0) == 0
    [row] = await rows(db)
    assert (row.status, row.attempt_count, row.last_error) == ("pending", 1, "ntfy unreachable")


@pytest.mark.asyncio
async def test_ntfy_queued_where_the_application_lost_it_is_skipped(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    await set_ntfy(db, n, sender(), me, url=f"{ntfy_server.url}/mine")
    await tell(db, n, me, "due:1")
    assert await DeliveryWorker(n, db).run_once(T0) == 1
    [row] = await rows(db)
    assert (row.status, row.last_error) == ("skipped", "ntfy is off on this server")
    assert ntfy_server.received == []


# -- the backend's own network --------------------------------------------------


@pytest.mark.asyncio
async def test_a_name_that_now_resolves_inside_the_network_is_not_dialled(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)

    async def internal(host: str, port: int) -> list[str]:
        return ["10.1.2.3"]

    s = NtfySender(client=direct(), resolve=internal)
    assert (await set_ntfy(db, n, s, me, url="https://ntfy.example.com/mine")).status_code == 200
    await tell(db, n, me, "due:1")
    assert await DeliveryWorker(n, db, ntfy=s).run_once(T0) == 1
    [row] = await rows(db)
    assert row.status == "failed"
    assert "ntfy.example.com" in row.last_error and "10.1.2.3" not in row.last_error
    assert ntfy_server.received == []


@pytest.mark.asyncio
async def test_the_address_judged_is_the_one_dialled(db, ntfy_server) -> None:  # noqa: F811
    """A name is resolved once, by the policy's resolver, and the address it
    accepted is dialled: ``ntfy.test`` resolves nowhere else, yet the fake on
    127.0.0.1 takes the connection."""

    n = notifier()
    me = await a_user(db)
    asked: list[str] = []

    async def fake_dns(host: str, port: int) -> list[str]:
        asked.append(host)
        return ["127.0.0.1"]

    s = sender(resolve=fake_dns)
    url = f"https://ntfy.test:{ntfy_server.port}/mine"
    assert (await set_ntfy(db, n, s, me, url=url)).status_code == 200
    await tell(db, n, me, "due:1")
    await DeliveryWorker(n, db, ntfy=s, backoff=lambda _: 60.0).run_once(T0)
    assert asked == ["ntfy.test"]
    assert ntfy_server.connections == 1
    # The fake speaks plain HTTP, so the TLS handshake it was offered fails.
    [row] = await rows(db)
    assert row.last_error == "ntfy unreachable"


def test_plain_http_is_only_for_an_address_the_policy_lets_in() -> None:
    assert NtfySender(policy=LOOPBACK).url_problem("http://127.0.0.1:8080/mine") is None
    assert NtfySender(policy=LOOPBACK).url_problem("http://ntfy.test/mine") is not None
    assert NtfySender().url_problem("http://127.0.0.1:8080/mine") is not None
    assert NtfySender().url_problem("https://ntfy.sh/my-random-topic") is None


# -- Send test ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_test_message_goes_to_the_callers_topic_and_is_rate_limited(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    s = sender()
    await set_ntfy(db, n, s, me, url=f"{ntfy_server.url}/mine", token="tk_me")
    await set_ntfy(db, n, s, other, url=f"{ntfy_server.url}/theirs")
    async with client(app_for(db, n, ntfy=s), me) as http:
        answer = await http.post("/notifications/ntfy/test")
        assert answer.status_code == 200 and answer.json() == {"sent": True, "error": None}
        [sent] = ntfy_server.received
        assert (sent["body"]["topic"], sent["authorization"]) == ("mine", "Bearer tk_me")
        statuses = [(await http.post("/notifications/ntfy/test")).status_code for _ in range(6)]
    assert statuses[-1] == 429
    ntfy_server.statuses = [401]
    async with client(app_for(db, n, ntfy=s), me) as http:
        failed = (await http.post("/notifications/ntfy/test")).json()
    assert failed["sent"] is False and "401" in failed["error"] and "tk_me" not in failed["error"]
    async with client(app_for(db, Notifier(EVENTS, TABLES)), me) as http:
        assert (await http.post("/notifications/ntfy/test")).status_code == 404


@pytest.mark.asyncio
async def test_a_test_message_without_a_topic_says_so(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    async with client(app_for(db, n, ntfy=sender()), me) as http:
        answer = await http.post("/notifications/ntfy/test")
    assert answer.status_code == 409 and answer.json()["detail"]["code"] == "notification.ntfy_not_set"
    assert ntfy_server.received == []


# -- at rest --------------------------------------------------------------------


class _Base(DeclarativeBase):
    pass


class _User(_Base):
    __tablename__ = "users"
    id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, default=uuid7)


KEYRING = Keyring.generate(SecretStorageFormat("thinginator:enc:v1:"))


class _SealedSettings(NotificationSettingsMixin, _Base):
    __tablename__ = "notification_settings"
    __ntfy_token_type__ = EncryptedText("notifications.ntfy_token", keyring=lambda: KEYRING)


@pytest.mark.asyncio
async def test_an_application_with_a_keyring_stores_the_token_sealed(tmp_path) -> None:
    engine = sqlite_test_engine(tmp_path / "sealed.db")
    async with engine.begin() as connection:
        await connection.run_sync(_Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session, session.begin():
            user = _User()
            session.add(user)
            await session.flush()
            session.add(_SealedSettings(user_id=user.id, ntfy_url="https://ntfy.sh/mine", ntfy_token="tk_secret"))
        async with sessions() as session:
            stored = (await session.execute(sa.text("SELECT ntfy_token FROM notification_settings"))).scalar_one()
            row = await session.get(_SealedSettings, user.id)
        assert "tk_secret" not in stored and stored.startswith("thinginator:enc:v1:")
        assert row.ntfy_token == "tk_secret"
    finally:
        await engine.dispose()
