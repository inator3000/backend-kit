"""Web Push: what reaches the browser, what the push service is told, which
subscriptions survive, and what the routes accept.

A fake browser holds a real P-256 key pair and auth secret, so every message
here is decrypted the way a browser decrypts it (RFC 8291) and every VAPID
token is verified against the served public key.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass

import http_ece
import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit.models import IntegerPrimaryKeyMixin
from inator_backend_kit.push import (
    MAX_PAYLOAD_BYTES,
    IntegerPushSubscriptionMixin,
    PushOutcome,
    PushPayloadTooLarge,
    PushRouterConfig,
    PushSender,
    PushSubscriptionInfo,
    SqlAlchemyPushSubscriptionStore,
    VapidConfig,
    create_push_router,
    generate_vapid_keys,
    vapid_config_from_env,
)
from inator_backend_kit.push.__main__ import main as push_cli
from inator_backend_kit.testing import asgi_client, sqlite_test_engine

FCM = "https://fcm.googleapis.com/fcm/send/"
MOZILLA = "https://updates.push.services.mozilla.com/wpush/v2/"
APPLE = "https://web.push.apple.com/"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class Browser:
    """One browser profile's push keys, as PushManager.subscribe makes them."""

    endpoint: str

    def __post_init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.secret = os.urandom(16)

    @property
    def subscription(self) -> PushSubscriptionInfo:
        public = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        return PushSubscriptionInfo(self.endpoint, b64(public), b64(self.secret))

    def json(self) -> dict:
        info = self.subscription
        return {
            "endpoint": info.endpoint,
            "expirationTime": None,
            "keys": {"p256dh": info.p256dh, "auth": info.auth},
        }

    def read(self, body: bytes) -> dict:
        return json.loads(
            http_ece.decrypt(
                body, private_key=self.key, auth_secret=self.secret, version="aes128gcm"
            )
        )


class MemoryStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[object, PushSubscriptionInfo]] = {}

    async def save(self, user_id, subscription) -> None:
        self.rows[subscription.endpoint] = (user_id, subscription)

    async def remove(self, user_id, endpoint) -> bool:
        if self.rows.get(endpoint, (None,))[0] == user_id:
            del self.rows[endpoint]
            return True
        return False

    async def for_user(self, user_id) -> Sequence[PushSubscriptionInfo]:
        return [info for owner, info in self.rows.values() if owner == user_id]

    async def prune(self, endpoint) -> None:
        self.rows.pop(endpoint, None)


class PushService:
    """Answers each endpoint with a chosen status and records what it got."""

    def __init__(self, statuses: dict[str, int] | None = None) -> None:
        self.statuses = statuses or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status = self.statuses.get(str(request.url), 201)
        headers = {"Retry-After": "30"} if status == 429 else {}
        return httpx.Response(status, headers=headers)

    def to(self, endpoint: str) -> list[httpx.Request]:
        return [request for request in self.requests if str(request.url) == endpoint]


@pytest.fixture
def vapid() -> VapidConfig:
    private, _ = generate_vapid_keys()
    return VapidConfig(private, "mailto:ops@example.org")


def sender_for(vapid, store, service, **options) -> PushSender:
    client = httpx.AsyncClient(transport=httpx.MockTransport(service))
    return PushSender(vapid, store, client=client, **options)


# --- VAPID -----------------------------------------------------------------


def test_env_without_push_variables_turns_push_off():
    assert vapid_config_from_env({}) is None


@pytest.mark.parametrize(
    "environ, named",
    [
        ({"WEB_PUSH_VAPID_SUBJECT": "mailto:a@b.org"}, "WEB_PUSH_VAPID_PRIVATE_KEY"),
        ({"WEB_PUSH_VAPID_PRIVATE_KEY": "x"}, "WEB_PUSH_VAPID_SUBJECT"),
        (
            {"WEB_PUSH_VAPID_PRIVATE_KEY": "x", "WEB_PUSH_VAPID_SUBJECT": "ops"},
            "WEB_PUSH_VAPID_SUBJECT",
        ),
    ],
)
def test_env_half_configured_refuses_to_start(environ, named):
    with pytest.raises(RuntimeError, match=named):
        vapid_config_from_env(environ)


def test_a_malformed_private_key_is_refused_without_quoting_it():
    secret = b64(os.urandom(31))
    with pytest.raises(RuntimeError) as refused:
        vapid_config_from_env(
            {"WEB_PUSH_VAPID_PRIVATE_KEY": secret, "WEB_PUSH_VAPID_SUBJECT": "mailto:a@b.org"}
        )
    assert "WEB_PUSH_VAPID_PRIVATE_KEY" in str(refused.value)
    assert secret not in str(refused.value)


def test_the_private_key_never_shows_in_repr(vapid):
    assert vapid.private_key not in repr(vapid)


def test_the_cli_prints_a_key_pair_the_env_reader_accepts(capsys):
    assert push_cli(["generate-vapid-keys", "--subject", "https://cook.example.org"]) == 0
    lines = dict(
        line.split("=", 1) for line in capsys.readouterr().out.splitlines() if "=" in line and not line.startswith("#")
    )
    config = vapid_config_from_env(lines)
    assert config is not None and config.subject == "https://cook.example.org"


def test_the_cli_refuses_a_subject_the_env_reader_would_refuse(capsys):
    with pytest.raises(SystemExit) as refused:
        push_cli(["generate-vapid-keys", "--subject", "ops@example.org"])
    assert refused.value.code == 2
    out = capsys.readouterr()
    assert "WEB_PUSH_VAPID_PRIVATE_KEY" not in out.out and "mailto:" in out.err


@pytest.mark.asyncio
async def test_the_vapid_token_verifies_against_the_served_public_key(vapid):
    service = PushService()
    store = MemoryStore()
    browser = Browser(FCM + "a")
    await store.save(1, browser.subscription)
    async with sender_for(vapid, store, service) as sender:
        await sender.send(1, "Coffee is ready")

    scheme, params = service.requests[0].headers["Authorization"].split(" ", 1)
    fields = dict(part.split("=", 1) for part in params.split(","))
    assert scheme == "vapid" and fields["k"] == vapid.public_key
    public = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), unb64(vapid.public_key))
    claims = jwt.decode(fields["t"], public, algorithms=["ES256"], audience="https://fcm.googleapis.com")
    assert claims["sub"] == "mailto:ops@example.org"


# --- sending ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_device_of_the_user_decrypts_the_notification(vapid):
    service = PushService()
    store = MemoryStore()
    phone, laptop, other = Browser(FCM + "phone"), Browser(MOZILLA + "laptop"), Browser(FCM + "x")
    await store.save(1, phone.subscription)
    await store.save(1, laptop.subscription)
    await store.save(2, other.subscription)
    async with sender_for(vapid, store, service) as sender:
        report = await sender.send(
            1, "Coffee is ready", "Lungo, 110 ml", tag="coffee", data={"brew": 7}, url="/coffee"
        )

    assert report.delivered == 2
    assert not service.to(other.endpoint)
    for browser in (phone, laptop):
        (request,) = service.to(browser.endpoint)
        message = browser.read(request.content)
        assert message["type"] == "show"
        assert (message["title"], message["body"], message["tag"]) == (
            "Coffee is ready",
            "Lungo, 110 ml",
            "coffee",
        )
        assert message["data"] == {"brew": 7} and message["url"] == "/coffee"
        assert message["renotify"] is True
        assert request.headers["Content-Encoding"] == "aes128gcm"


@pytest.mark.asyncio
async def test_ttl_and_urgency_reach_the_push_service(vapid):
    service = PushService()
    store = MemoryStore()
    await store.save(1, Browser(FCM + "a").subscription)
    async with sender_for(vapid, store, service) as sender:
        await sender.send(1, "Refill water", ttl=600, urgency="high")
    (request,) = service.requests
    assert request.headers["TTL"] == "600" and request.headers["Urgency"] == "high"


@pytest.mark.asyncio
async def test_a_replacement_shares_the_topic_and_does_not_alert_again(vapid):
    service = PushService()
    store = MemoryStore()
    browser = Browser(FCM + "a")
    await store.save(1, browser.subscription)
    async with sender_for(vapid, store, service) as sender:
        await sender.send(1, "Brewing", tag="coffee")
        await sender.replace(1, "coffee", "Coffee is ready")
        await sender.send(1, "Timer done", tag="timer-1")

    first, second, third = service.requests
    assert first.headers["Topic"] == second.headers["Topic"] != third.headers["Topic"]
    replaced = browser.read(second.content)
    assert replaced["tag"] == "coffee" and "renotify" not in replaced


@pytest.mark.asyncio
async def test_withdraw_tells_the_browser_which_tag_to_close(vapid):
    service = PushService()
    store = MemoryStore()
    browser = Browser(FCM + "a")
    await store.save(1, browser.subscription)
    async with sender_for(vapid, store, service) as sender:
        report = await sender.withdraw(1, "coffee")
    assert report.delivered == 1
    assert browser.read(service.requests[0].content) == {"v": 1, "type": "withdraw", "tag": "coffee"}


@pytest.mark.asyncio
async def test_withdraw_is_not_sent_to_safari_unless_asked(vapid):
    store = MemoryStore()
    await store.save(1, Browser(APPLE + "iphone").subscription)
    await store.save(1, Browser(FCM + "pixel").subscription)

    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        report = await sender.withdraw(1, "coffee")
        shown = await sender.send(1, "Coffee is ready", tag="coffee")
    assert [str(r.url) for r in service.requests[:1]] == [FCM + "pixel"]
    assert report.count(PushOutcome.SKIPPED) == 1 and shown.delivered == 2

    service = PushService()
    async with sender_for(vapid, store, service, withdraw_to_silent_intolerant=True) as sender:
        assert (await sender.withdraw(1, "coffee")).delivered == 2


@pytest.mark.parametrize("status", [404, 410])
@pytest.mark.asyncio
async def test_a_subscription_the_push_service_calls_gone_is_pruned(vapid, status):
    gone, alive = Browser(FCM + "gone"), Browser(FCM + "alive")
    store = MemoryStore()
    await store.save(1, gone.subscription)
    await store.save(1, alive.subscription)
    async with sender_for(vapid, store, PushService({gone.endpoint: status})) as sender:
        report = await sender.send(1, "Grounds container full")
    assert report.pruned == 1 and report.delivered == 1
    assert [info.endpoint for info in await store.for_user(1)] == [alive.endpoint]


@pytest.mark.parametrize("status", [400, 403, 413, 429, 500, 503])
@pytest.mark.asyncio
async def test_a_refusal_that_is_not_gone_keeps_the_subscription(vapid, status):
    browser = Browser(FCM + "a")
    store = MemoryStore()
    await store.save(1, browser.subscription)
    async with sender_for(vapid, store, PushService({browser.endpoint: status})) as sender:
        report = await sender.send(1, "Refill water")
    (result,) = report.results
    assert result.outcome is PushOutcome.FAILED and result.status == status
    assert result.retry_after == ("30" if status == 429 else None)
    assert len(await store.for_user(1)) == 1


@pytest.mark.asyncio
async def test_an_unreachable_push_service_is_a_failure_not_an_exception(vapid):
    def unreachable(request):
        raise httpx.ConnectError("refused", request=request)

    store = MemoryStore()
    await store.save(1, Browser(FCM + "a").subscription)
    client = httpx.AsyncClient(transport=httpx.MockTransport(unreachable))
    report = await PushSender(vapid, store, client=client).send(1, "Refill water")
    assert report.failed == 1 and len(await store.for_user(1)) == 1


@pytest.mark.asyncio
async def test_a_stored_endpoint_outside_the_push_services_is_never_dialled(vapid):
    service = PushService()
    store = MemoryStore()
    await store.save(1, Browser("https://10.0.0.5/admin").subscription)
    async with sender_for(vapid, store, service) as sender:
        report = await sender.send(1, "Coffee is ready")
    assert not service.requests and report.count(PushOutcome.REFUSED) == 1


@pytest.mark.asyncio
async def test_an_oversized_message_is_refused_before_anything_is_sent(vapid):
    service = PushService()
    store = MemoryStore()
    await store.save(1, Browser(FCM + "a").subscription)
    async with sender_for(vapid, store, service) as sender:
        with pytest.raises(PushPayloadTooLarge):
            await sender.send(1, "Recipe", "x" * MAX_PAYLOAD_BYTES)
        # The largest message that fits still encrypts into one record.
        report = await sender.send(1, "R", "x" * (MAX_PAYLOAD_BYTES - 200))
    assert report.delivered == 1 and len(service.requests) == 1


@pytest.mark.parametrize(
    "url", ["https://evil.example/", "//evil.example/x", "coffee", "/\t/evil.example/x", "/\n/evil.example", "/coffee now"]
)
@pytest.mark.asyncio
async def test_a_click_target_off_the_application_origin_is_refused(vapid, url):
    async with sender_for(vapid, MemoryStore(), PushService()) as sender:
        with pytest.raises(ValueError):
            await sender.send(1, "Coffee", url=url)


@pytest.mark.asyncio
async def test_logs_name_the_host_but_not_the_endpoint_or_token(vapid, caplog):
    secret_path = "capability-" + b64(os.urandom(12))
    browser = Browser(FCM + secret_path)
    store = MemoryStore()
    await store.save(1, browser.subscription)
    service = PushService({browser.endpoint: 403})
    caplog.set_level(logging.DEBUG)
    async with sender_for(vapid, store, service) as sender:
        await sender.send(1, "Coffee")
    text = caplog.text
    assert "fcm.googleapis.com" in text
    token = service.requests[0].headers["Authorization"]
    for secret in (secret_path, token.split("t=")[1].split(",")[0], vapid.private_key, browser.subscription.auth):
        assert secret not in text


def off_curve(endpoint: str) -> PushSubscriptionInfo:
    """A subscription whose p256dh has the right length and prefix but is no P-256 point."""

    good = Browser(endpoint).subscription
    return PushSubscriptionInfo(endpoint, b64(b"\x04" + b"\x01" * 64), good.auth)


@pytest.mark.asyncio
async def test_a_stored_key_off_the_curve_is_pruned_and_the_other_devices_still_get_the_message(vapid):
    good = Browser(FCM + "good")
    store = MemoryStore()
    await store.save(1, off_curve(FCM + "bad"))
    await store.save(1, good.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        report = await sender.send(1, "Coffee is ready")
    assert report.delivered == 1 and report.pruned == 1
    assert [str(r.url) for r in service.requests] == [good.endpoint]
    assert [info.endpoint for info in await store.for_user(1)] == [good.endpoint]


class BrokenPruneStore(MemoryStore):
    async def prune(self, endpoint) -> None:
        raise RuntimeError("database is down")


@pytest.mark.asyncio
async def test_one_devices_failure_is_its_own_result_not_an_exception(vapid):
    gone, alive = Browser(FCM + "gone"), Browser(FCM + "alive")
    store = BrokenPruneStore()
    await store.save(1, gone.subscription)
    await store.save(1, alive.subscription)
    async with sender_for(vapid, store, PushService({gone.endpoint: 410})) as sender:
        report = await sender.send(1, "Coffee is ready")
    outcomes = sorted(result.outcome for result in report.results)
    assert outcomes == [PushOutcome.DELIVERED, PushOutcome.FAILED]


@pytest.mark.asyncio
async def test_a_redirect_is_not_followed_even_by_a_client_that_follows_them(vapid):
    browser = Browser(FCM + "a")
    store = MemoryStore()
    await store.save(1, browser.subscription)
    requests: list[httpx.Request] = []

    def redirecting(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "http://127.0.0.1:5432/"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(redirecting), follow_redirects=True)
    report = await PushSender(vapid, store, client=client).send(1, "Coffee")
    assert len(requests) == 1
    (result,) = report.results
    assert result.outcome is PushOutcome.FAILED and result.status == 307


@pytest.mark.asyncio
async def test_a_widened_host_list_is_redacted_from_the_logs_too(vapid, caplog):
    secret_path = "capability-" + b64(os.urandom(12))
    fork = Browser("https://push.example-fork.net/send/" + secret_path)
    store = MemoryStore()
    await store.save(1, fork.subscription)
    caplog.set_level(logging.DEBUG)
    allowed = ("fcm.googleapis.com", "push.example-fork.net")
    async with sender_for(vapid, store, PushService(), allowed_hosts=allowed) as sender:
        assert (await sender.send(1, "Coffee")).delivered == 1
    assert "push.example-fork.net" in caplog.text
    assert secret_path not in caplog.text


# --- the SQLAlchemy store ------------------------------------------------------


class Base(DeclarativeBase):
    pass


class User(Base, IntegerPrimaryKeyMixin):
    __tablename__ = "users"


class PushSubscriptionRow(Base, IntegerPushSubscriptionMixin):
    __tablename__ = "push_subscriptions"


@pytest_asyncio.fixture
async def sql_store(tmp_path):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    engine = sqlite_test_engine(tmp_path / "push.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add_all([User(id=1), User(id=2)])
    yield SqlAlchemyPushSubscriptionStore(sessions, PushSubscriptionRow, max_per_user=3)
    await engine.dispose()


async def endpoints(store, user_id) -> set[str]:
    return {info.endpoint for info in await store.for_user(user_id)}


@pytest.mark.asyncio
async def test_saving_an_endpoint_again_updates_it_in_place(sql_store):
    first = Browser(FCM + "a").subscription
    await sql_store.save(1, first)
    renewed = PushSubscriptionInfo(first.endpoint, Browser(FCM + "a").subscription.p256dh, first.auth)
    await sql_store.save(1, renewed)
    (stored,) = await sql_store.for_user(1)
    assert stored.p256dh == renewed.p256dh


@pytest.mark.asyncio
async def test_an_endpoint_moves_to_the_user_who_saved_it_last(sql_store):
    shared = Browser(FCM + "family-tablet").subscription
    await sql_store.save(1, shared)
    await sql_store.save(2, shared)
    assert await endpoints(sql_store, 1) == set()
    assert await endpoints(sql_store, 2) == {shared.endpoint}


@pytest.mark.asyncio
async def test_a_user_keeps_only_the_most_recently_saved_subscriptions(sql_store):
    browsers = [Browser(FCM + str(n)) for n in range(4)]
    for browser in browsers:
        await sql_store.save(1, browser.subscription)
    assert await endpoints(sql_store, 1) == {b.endpoint for b in browsers[1:]}
    await sql_store.save(1, browsers[1].subscription)  # seen again: now the newest
    await sql_store.save(1, Browser(FCM + "new").subscription)
    assert await endpoints(sql_store, 1) == {browsers[1].endpoint, browsers[3].endpoint, FCM + "new"}


@pytest.mark.asyncio
async def test_remove_forgets_only_the_callers_own_endpoint(sql_store):
    mine, theirs = Browser(FCM + "mine").subscription, Browser(FCM + "theirs").subscription
    await sql_store.save(1, mine)
    await sql_store.save(2, theirs)
    assert await sql_store.remove(1, theirs.endpoint) is False
    assert await sql_store.remove(1, mine.endpoint) is True
    assert await endpoints(sql_store, 1) == set()
    assert await endpoints(sql_store, 2) == {theirs.endpoint}


@pytest.mark.asyncio
async def test_prune_forgets_the_endpoint_whoever_owns_it(sql_store):
    gone = Browser(FCM + "gone").subscription
    await sql_store.save(2, gone)
    await sql_store.prune(gone.endpoint)
    assert await endpoints(sql_store, 2) == set()


@pytest.mark.asyncio
async def test_the_sender_prunes_a_gone_subscription_from_the_table(sql_store, vapid):
    gone = Browser(FCM + "gone")
    await sql_store.save(1, gone.subscription)
    async with sender_for(vapid, sql_store, PushService({gone.endpoint: 410})) as sender:
        await sender.send(1, "Coffee is ready")
    assert await endpoints(sql_store, 1) == set()


# --- routes ---------------------------------------------------------------------


def make_app(vapid, store, *, sender=None) -> FastAPI:
    async def current_user(x_user: int | None = Header(default=None)):
        if x_user is None:
            raise HTTPException(401, "Not authenticated")
        return type("U", (), {"id": x_user})()

    app = FastAPI()
    app.include_router(
        create_push_router(
            PushRouterConfig(vapid=vapid, store=store, get_current_user=current_user, sender=sender)
        )
    )
    return app


@pytest.mark.asyncio
async def test_the_routes_need_a_signed_in_user(vapid):
    async with asgi_client(make_app(vapid, MemoryStore())) as client:
        for method, path in (("GET", "/push/vapid-public-key"), ("POST", "/push/subscribe"), ("POST", "/push/unsubscribe")):
            assert (await client.request(method, path, json={})).status_code == 401


@pytest.mark.asyncio
async def test_the_served_key_is_the_one_the_sender_signs_with(vapid):
    async with asgi_client(make_app(vapid, MemoryStore()), headers={"X-User": "1"}) as client:
        response = await client.get("/push/vapid-public-key")
    assert response.json() == {"public_key": vapid.public_key}
    assert len(unb64(vapid.public_key)) == 65


@pytest.mark.asyncio
async def test_subscribe_stores_the_browsers_subscription_for_the_caller(vapid, sql_store):
    browser = Browser(FCM + "phone")
    async with asgi_client(make_app(vapid, sql_store), headers={"X-User": "2"}) as client:
        response = await client.post("/push/subscribe", json=browser.json())
    assert response.status_code == 204
    assert await endpoints(sql_store, 2) == {browser.endpoint}


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/a",
        "https://127.0.0.1/x",
        "https://fcm.googleapis.com.evil.example/x",
        "https://user:pw@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
        "https://metadata.google.internal/computeMetadata/v1/",
    ],
)
@pytest.mark.asyncio
async def test_subscribe_refuses_an_endpoint_outside_the_push_services(vapid, endpoint):
    store = MemoryStore()
    body = Browser(endpoint).json()
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        response = await client.post("/push/subscribe", json=body)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "push_subscription_invalid"
    assert store.rows == {}


@pytest.mark.parametrize(
    "keys",
    [
        {"p256dh": "AAAA", "auth": b64(os.urandom(16))},
        {"p256dh": None, "auth": "short"},
        {"p256dh": off_curve(FCM + "a").p256dh, "auth": b64(os.urandom(16))},
    ],
)
@pytest.mark.asyncio
async def test_subscribe_refuses_keys_that_cannot_encrypt(vapid, keys):
    store = MemoryStore()
    body = Browser(FCM + "a").json()
    body["keys"] = {"p256dh": keys["p256dh"] or body["keys"]["p256dh"], "auth": keys["auth"]}
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        response = await client.post("/push/subscribe", json=body)
    assert response.status_code == 422 and store.rows == {}


@pytest.mark.asyncio
async def test_unsubscribe_removes_the_callers_endpoint_and_no_one_elses(vapid, sql_store):
    mine, theirs = Browser(FCM + "mine"), Browser(FCM + "theirs")
    await sql_store.save(1, mine.subscription)
    await sql_store.save(2, theirs.subscription)
    async with asgi_client(make_app(vapid, sql_store), headers={"X-User": "1"}) as client:
        foreign = await client.post("/push/unsubscribe", json={"endpoint": theirs.endpoint})
        own = await client.post("/push/unsubscribe", json={"endpoint": mine.endpoint})
        again = await client.post("/push/unsubscribe", json={"endpoint": mine.endpoint})
    assert foreign.status_code == own.status_code == again.status_code == 204
    assert await endpoints(sql_store, 1) == set()
    assert await endpoints(sql_store, 2) == {theirs.endpoint}


@pytest.mark.asyncio
async def test_the_test_route_notifies_the_caller_and_is_rate_limited(vapid):
    store = MemoryStore()
    browser = Browser(FCM + "a")
    await store.save(1, browser.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        app = make_app(vapid, store, sender=sender)
        async with asgi_client(app, headers={"X-User": "1"}) as client:
            first = await client.post("/push/test")
            statuses = [(await client.post("/push/test")).status_code for _ in range(6)]
    assert first.json() == {"delivered": 1, "failed": 0}
    assert browser.read(service.requests[0].content)["title"] == "Notifications are on"
    assert statuses[-1] == 429


@pytest.mark.asyncio
async def test_without_a_sender_there_is_no_test_route(vapid):
    async with asgi_client(make_app(vapid, MemoryStore()), headers={"X-User": "1"}) as client:
        assert (await client.post("/push/test")).status_code == 404
