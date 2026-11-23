"""The ntfy channel as a user meets it: their own topic on the server the
operator configured, what reaches the ntfy app, and what happens when the
server is down or refuses.

Nothing dials out: a fake ntfy server on 127.0.0.1 records each publish.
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

from inator_backend_kit.notifications import (
    Channel,
    DeliveryWorker,
    EventRegistry,
    NotificationEvent,
    Notifier,
    NtfyConfig,
    NtfySender,
    ntfy_config_from_env,
)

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

SECRET = "s" * 40
EVENTS = EventRegistry(
    [
        NotificationEvent(
            "maintenance.due",
            "Maintenance due",
            defaults={Channel.INBOX: True, Channel.NTFY: True},
        ),
    ]
)


@dataclass
class FakeNtfy:
    """A local ntfy server: answers each publish with the next status
    (default 200) and keeps what it was sent."""

    statuses: list[int] = field(default_factory=list)
    received: list[dict[str, Any]] = field(default_factory=list)
    url: str = ""


@pytest.fixture
def ntfy_server() -> Iterator[FakeNtfy]:
    fake = FakeNtfy()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            fake.received.append(
                {
                    "path": self.path,
                    "authorization": self.headers.get("Authorization"),
                    "body": json.loads(self.rfile.read(length) or b"{}"),
                }
            )
            status = fake.statuses.pop(0) if fake.statuses else 200
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id":"x"}')

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def ntfy_for(server: FakeNtfy, **options: Any) -> NtfySender:
    config = NtfyConfig(
        url=server.url,
        topic_secret=SECRET,
        topic_prefix="thinginator",
        public_origin=options.pop("public_origin", "https://things.example"),
        **options,
    )
    return NtfySender(config, client=direct())


def direct() -> httpx.AsyncClient:
    """A client that ignores this host's proxy variables: the fake is local."""

    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(), follow_redirects=False)


def notifier() -> Notifier:
    return Notifier(EVENTS, TABLES, available=(Channel.INBOX, Channel.NTFY))


async def rows(sessions) -> list[Any]:
    async with sessions() as session:
        return list((await session.execute(sa.select(NotificationDelivery))).scalars())


# -- configuration ------------------------------------------------------------


def test_ntfy_is_off_without_its_url_and_refuses_half_a_configuration() -> None:
    assert ntfy_config_from_env({}, topic_prefix="thinginator") is None
    with pytest.raises(RuntimeError, match="NTFY_TOPIC_SECRET"):
        ntfy_config_from_env({"NTFY_URL": "https://ntfy.sh"}, topic_prefix="thinginator")
    with pytest.raises(RuntimeError, match="NTFY_URL"):
        ntfy_config_from_env({"NTFY_TOPIC_SECRET": SECRET}, topic_prefix="thinginator")


def test_a_short_secret_or_plain_http_to_another_host_is_refused_without_echoing_it() -> None:
    with pytest.raises(RuntimeError) as short:
        ntfy_config_from_env(
            {"NTFY_URL": "https://ntfy.sh", "NTFY_TOPIC_SECRET": "tooshort"}, topic_prefix="t"
        )
    assert "tooshort" not in str(short.value)
    with pytest.raises(RuntimeError, match="https"):
        ntfy_config_from_env(
            {"NTFY_URL": "http://ntfy.example", "NTFY_TOPIC_SECRET": SECRET}, topic_prefix="t"
        )


def test_each_account_has_its_own_unguessable_topic_that_stays_put() -> None:
    config = ntfy_config_from_env(
        {"NTFY_URL": "https://ntfy.example/", "NTFY_TOPIC_SECRET": SECRET}, topic_prefix="thinginator"
    )
    assert config is not None
    me, other = UUID(int=1), UUID(int=2)
    mine = config.topic(me)
    assert mine == config.topic(me)
    assert mine != config.topic(other)
    assert mine.startswith("thinginator-") and str(me) not in mine and len(mine) <= 64
    other_secret = NtfyConfig(url="https://ntfy.example", topic_secret="t" * 40, topic_prefix="thinginator")
    assert other_secret.topic(me) != mine
    assert config.subscribe_url(me) == f"https://ntfy.example/{mine}"


# -- delivery -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_notification_reaches_the_users_own_topic_once(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1", title="Change the filter", body="Water filter · Kitchen", url="/things/7")
    sender = ntfy_for(ntfy_server, token="tk_secret")
    worker = DeliveryWorker(n, db, ntfy=sender)
    assert await worker.run_once(T0) == 1
    assert await worker.run_once(T0 + timedelta(minutes=5)) == 0
    [sent] = ntfy_server.received
    assert sent["authorization"] == "Bearer tk_secret"
    assert sent["body"]["topic"] == sender.config.topic(user)
    assert (sent["body"]["title"], sent["body"]["message"]) == ("Change the filter", "Water filter · Kitchen")
    assert sent["body"]["click"] == "https://things.example/things/7"
    [row] = await rows(db)
    assert (row.channel, row.status, row.available_at) == ("ntfy", "sent", None)


@pytest.mark.asyncio
async def test_a_notification_without_a_body_still_carries_a_message(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1", title="Change the filter")
    await DeliveryWorker(n, db, ntfy=ntfy_for(ntfy_server, public_origin=None)).run_once(T0)
    [sent] = ntfy_server.received
    assert sent["body"]["message"] == "Change the filter"
    assert "click" not in sent["body"]
    assert sent["authorization"] is None


@pytest.mark.asyncio
async def test_a_server_that_is_down_is_tried_again_and_then_given_up(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1")
    ntfy_server.statuses = [503, 429, 503]
    worker = DeliveryWorker(n, db, ntfy=ntfy_for(ntfy_server), max_attempts=3, backoff=lambda _: 60.0)
    at = T0
    for _ in range(3):
        assert await worker.run_once(at) == 0
        at += timedelta(seconds=61)
    assert len(ntfy_server.received) == 3
    [row] = await rows(db)
    assert (row.status, row.attempt_count, row.last_error) == ("failed", 3, "ntfy answered 503")


@pytest.mark.asyncio
async def test_a_refusal_is_not_retried_and_its_reason_names_no_secret(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1")
    ntfy_server.statuses = [403]
    sender = ntfy_for(ntfy_server, token="tk_secret")
    worker = DeliveryWorker(n, db, ntfy=sender)
    assert await worker.run_once(T0) == 1
    assert await worker.run_once(T0 + timedelta(hours=2)) == 0
    assert len(ntfy_server.received) == 1
    [row] = await rows(db)
    assert row.status == "failed"
    assert "403" in row.last_error
    assert "tk_secret" not in row.last_error and sender.config.topic(user) not in row.last_error


@pytest.mark.asyncio
async def test_an_unreachable_server_is_retried(db) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1")
    sender = NtfySender(
        NtfyConfig(url="http://127.0.0.1:9", topic_secret=SECRET, topic_prefix="t"), client=direct()
    )
    worker = DeliveryWorker(n, db, ntfy=sender, backoff=lambda _: 60.0)
    assert await worker.run_once(T0) == 0
    [row] = await rows(db)
    assert (row.status, row.attempt_count, row.last_error) == ("pending", 1, "ntfy unreachable")


@pytest.mark.asyncio
async def test_ntfy_queued_on_a_server_that_lost_it_is_skipped(db) -> None:  # noqa: F811
    n = notifier()
    user = await a_user(db)
    await tell(db, n, user, "due:1")
    assert await DeliveryWorker(n, db).run_once(T0) == 1
    [row] = await rows(db)
    assert (row.status, row.last_error) == ("skipped", "ntfy is off on this server")


# -- the routes ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_settings_show_each_user_only_their_own_topic(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me, other = await a_user(db), await a_user(db)
    sender = ntfy_for(ntfy_server)
    app = app_for(db, n, ntfy=sender)
    async with client(app, me) as http:
        body = (await http.get("/notifications/preferences")).json()
    assert body["ntfy"] == {
        "server": ntfy_server.url,
        "topic": sender.config.topic(me),
        "subscribe_url": f"{ntfy_server.url}/{sender.config.topic(me)}",
    }
    assert sender.config.topic(other) not in json.dumps(body)
    assert {c["key"]: c["available"] for c in body["channels"]} == {
        "inbox": True,
        "push": False,
        "ntfy": True,
    }
    async with client(app_for(db, Notifier(EVENTS, TABLES)), me) as http:
        assert (await http.get("/notifications/preferences")).json()["ntfy"] is None


@pytest.mark.asyncio
async def test_a_test_message_goes_to_the_callers_topic_and_is_rate_limited(db, ntfy_server) -> None:  # noqa: F811
    n = notifier()
    me = await a_user(db)
    sender = ntfy_for(ntfy_server)
    async with client(app_for(db, n, ntfy=sender), me) as http:
        answer = await http.post("/notifications/ntfy/test")
        assert answer.status_code == 200 and answer.json() == {"sent": True}
        assert ntfy_server.received[0]["body"]["topic"] == sender.config.topic(me)
        statuses = [(await http.post("/notifications/ntfy/test")).status_code for _ in range(6)]
    assert statuses[-1] == 429
    ntfy_server.statuses = [500]
    async with client(app_for(db, n, ntfy=sender), me) as http:
        assert (await http.post("/notifications/ntfy/test")).json() == {"sent": False}
    async with client(app_for(db, Notifier(EVENTS, TABLES)), me) as http:
        assert (await http.post("/notifications/ntfy/test")).status_code == 404
