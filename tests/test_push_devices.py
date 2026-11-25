"""A user's push devices: the test that reaches only the browser it was
pressed in, and the list of devices with their names, a test each, rename
and remove, each limited to the caller's own subscriptions.

Every message is decrypted the way the browser would (``Browser.read``), so
"reached this device" means that device could read it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Header, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import DeclarativeBase

from inator_backend_kit.models import IntegerPrimaryKeyMixin
from inator_backend_kit.push import (
    IntegerPushSubscriptionMixin,
    PushRouterConfig,
    SqlAlchemyPushSubscriptionStore,
    create_push_router,
    endpoint_digest,
)
from inator_backend_kit.testing import asgi_client, sqlite_test_engine
from tests.test_push import FCM, MOZILLA, Browser, PushService, sender_for, vapid  # noqa: F401


class Base(DeclarativeBase):
    pass


class User(Base, IntegerPrimaryKeyMixin):
    __tablename__ = "users"


class Device(Base, IntegerPushSubscriptionMixin):
    __tablename__ = "push_subscriptions"


@pytest_asyncio.fixture
async def sessions(tmp_path):
    engine = sqlite_test_engine(tmp_path / "devices.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    made = async_sessionmaker(engine, expire_on_commit=False)
    async with made() as session, session.begin():
        session.add_all([User(id=1), User(id=2)])
    yield made
    await engine.dispose()


@pytest.fixture
def store(sessions):
    return SqlAlchemyPushSubscriptionStore(sessions, Device, max_per_user=3)


def make_app(vapid, store, sender=None) -> FastAPI:  # noqa: F811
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


def subscribe_body(browser: Browser, **extra) -> dict:
    return {**browser.json(), **extra}


async def device_ids(client) -> dict[str, str]:
    """Each listed device's endpoint digest → id."""

    return {item["endpoint_sha256"]: item["id"] for item in (await client.get("/push/devices")).json()}


# --- Send test: only the browser it was pressed in ---------------------------


@pytest.mark.asyncio
async def test_the_test_from_this_device_reaches_only_this_device(vapid, store):  # noqa: F811
    phone, laptop = Browser(FCM + "phone"), Browser(MOZILLA + "laptop")
    await store.save(1, phone.subscription)
    await store.save(1, laptop.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        async with asgi_client(make_app(vapid, store, sender), headers={"X-User": "1"}) as client:
            response = await client.post("/push/test", json={"endpoint": laptop.endpoint})
    assert response.status_code == 200
    assert response.json() == {"delivered": 1, "failed": 0}
    assert service.to(phone.endpoint) == []
    (request,) = service.to(laptop.endpoint)
    assert laptop.read(request.content)["title"] == "Notifications are on"


@pytest.mark.asyncio
async def test_the_test_to_another_users_endpoint_is_not_found_and_sends_nothing(vapid, store):  # noqa: F811
    mine, theirs = Browser(FCM + "mine"), Browser(FCM + "theirs")
    await store.save(1, mine.subscription)
    await store.save(2, theirs.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        async with asgi_client(make_app(vapid, store, sender), headers={"X-User": "1"}) as client:
            foreign = await client.post("/push/test", json={"endpoint": theirs.endpoint})
            unknown = await client.post("/push/test", json={"endpoint": FCM + "nobody"})
    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json()["detail"]["code"] == "push_device_not_found"
    assert service.requests == []


# --- the device list --------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_shows_the_callers_devices_with_name_added_and_last_sent(vapid, store):  # noqa: F811
    phone, laptop, theirs = Browser(FCM + "phone"), Browser(MOZILLA + "laptop"), Browser(FCM + "x")
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        app = make_app(vapid, store, sender)
        async with asgi_client(app, headers={"X-User": "1"}) as client:
            assert (await client.post("/push/subscribe", json=subscribe_body(phone, name="Chrome · Android"))).status_code == 204
            await client.post("/push/subscribe", json=subscribe_body(laptop, name="Firefox · Linux"))
            await client.post("/push/test", json={"endpoint": phone.endpoint})
            listed = (await client.get("/push/devices")).json()
        async with asgi_client(app, headers={"X-User": "2"}) as other:
            await other.post("/push/subscribe", json=subscribe_body(theirs, name="Safari · iOS"))
            assert len((await other.get("/push/devices")).json()) == 1
    by_name = {item["name"]: item for item in listed}
    assert set(by_name) == {"Chrome · Android", "Firefox · Linux"}
    assert by_name["Chrome · Android"]["endpoint_sha256"] == endpoint_digest(phone.endpoint)
    assert by_name["Chrome · Android"]["last_sent_at"] is not None
    assert by_name["Firefox · Linux"]["last_sent_at"] is None
    assert all(item["created_at"] for item in listed)
    assert not any("endpoint" in item or "p256dh" in item for item in listed)


@pytest.mark.asyncio
async def test_a_resubscribe_keeps_the_name_the_user_gave(vapid, store):  # noqa: F811
    phone = Browser(FCM + "phone")
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        await client.post("/push/subscribe", json=subscribe_body(phone, name="Chrome · Android"))
        (device_id,) = (await device_ids(client)).values()
        renamed = await client.patch(f"/push/devices/{device_id}", json={"name": "  Kitchen   tablet "})
        await client.post("/push/subscribe", json=subscribe_body(phone, name="Chrome · Android", resume=True))
        (listed,) = (await client.get("/push/devices")).json()
    assert renamed.status_code == 200 and renamed.json()["name"] == "Kitchen tablet"
    assert listed["name"] == "Kitchen tablet"


@pytest.mark.asyncio
async def test_a_device_saved_before_names_gets_its_name_on_the_next_visit(vapid, store):  # noqa: F811
    phone = Browser(FCM + "phone")
    await store.save(1, phone.subscription)  # an older UI kit: no name
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        assert (await client.get("/push/devices")).json()[0]["name"] is None
        await client.post("/push/subscribe", json=subscribe_body(phone, name="Chrome · Android", resume=True))
        assert (await client.get("/push/devices")).json()[0]["name"] == "Chrome · Android"


@pytest.mark.parametrize("name", ["", "   ", "x" * 65, "line\nbreak", "tab\there"])
@pytest.mark.asyncio
async def test_a_rename_refuses_a_blank_long_or_control_character_name(vapid, store, name):  # noqa: F811
    await store.save(1, Browser(FCM + "phone").subscription)
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        (device_id,) = (await device_ids(client)).values()
        response = await client.patch(f"/push/devices/{device_id}", json={"name": name})
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_per_device_test_reaches_that_device_only(vapid, store):  # noqa: F811
    phone, laptop = Browser(FCM + "phone"), Browser(MOZILLA + "laptop")
    await store.save(1, phone.subscription)
    await store.save(1, laptop.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        async with asgi_client(make_app(vapid, store, sender), headers={"X-User": "1"}) as client:
            ids = await device_ids(client)
            response = await client.post(f"/push/devices/{ids[endpoint_digest(phone.endpoint)]}/test")
    assert response.json() == {"delivered": 1, "failed": 0}
    assert service.to(laptop.endpoint) == []
    assert len(service.to(phone.endpoint)) == 1


@pytest.mark.asyncio
async def test_a_removed_device_is_sent_nothing_even_while_it_is_offline(vapid, store):  # noqa: F811
    phone, laptop = Browser(FCM + "phone"), Browser(MOZILLA + "laptop")
    await store.save(1, phone.subscription)
    await store.save(1, laptop.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        async with asgi_client(make_app(vapid, store, sender), headers={"X-User": "1"}) as client:
            ids = await device_ids(client)
            removed = await client.delete(f"/push/devices/{ids[endpoint_digest(laptop.endpoint)]}")
            listed = await device_ids(client)
        report = await sender.send(1, "Coffee is ready")
    assert removed.status_code == 204
    assert set(listed) == {endpoint_digest(phone.endpoint)}
    assert service.to(laptop.endpoint) == []
    assert [result.host for result in report.results] == ["fcm.googleapis.com"]
    assert len(service.to(phone.endpoint)) == 1


@pytest.mark.asyncio
async def test_a_removed_device_does_not_come_back_when_it_next_opens_the_app(vapid, store):  # noqa: F811
    laptop = Browser(MOZILLA + "laptop")
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        await client.post("/push/subscribe", json=subscribe_body(laptop, name="Firefox · Linux"))
        (device_id,) = (await device_ids(client)).values()
        await client.delete(f"/push/devices/{device_id}")
        # The laptop opens the app: its page re-sends the subscription it holds.
        resumed = await client.post("/push/subscribe", json=subscribe_body(laptop, resume=True))
        after_resume = await client.get("/push/devices")
        # Turning notifications on there again is the user's choice: it is back.
        enabled = await client.post("/push/subscribe", json=subscribe_body(laptop, name="Firefox · Linux"))
        after_enable = await client.get("/push/devices")
    assert resumed.status_code == 409
    assert resumed.json()["detail"]["code"] == "push_subscription_removed"
    assert after_resume.json() == []
    assert enabled.status_code == 204
    assert [item["name"] for item in after_enable.json()] == ["Firefox · Linux"]


@pytest.mark.asyncio
async def test_a_removed_device_keeps_no_endpoint_or_keys(vapid, store, sessions):  # noqa: F811
    laptop = Browser(MOZILLA + "laptop")
    await store.save(1, laptop.subscription)
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        (device_id,) = (await device_ids(client)).values()
        await client.delete(f"/push/devices/{device_id}")
    async with sessions() as session:
        rows = (await session.execute(select(Device.endpoint, Device.p256dh, Device.auth))).all()
    assert all(laptop.endpoint not in row and laptop.subscription.p256dh not in row for row in rows)


@pytest.mark.asyncio
async def test_a_removed_device_cannot_be_removed_again_or_renamed(vapid, store, sessions):  # noqa: F811
    laptop = Browser(MOZILLA + "laptop")
    await store.save(1, laptop.subscription)
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        (device_id,) = (await device_ids(client)).values()
        first = await client.delete(f"/push/devices/{device_id}")
        again = await client.delete(f"/push/devices/{device_id}")
        renamed = await client.patch(f"/push/devices/{device_id}", json={"name": "Back again"})
    assert first.status_code == 204
    assert again.status_code == renamed.status_code == 404
    async with sessions() as session:
        (name,) = (await session.execute(select(Device.name))).scalars()
    assert name is None


@pytest.mark.asyncio
async def test_a_signed_out_device_still_comes_back_on_its_next_visit(vapid, store):  # noqa: F811
    # Forgetting a subscription (sign out everywhere, a pruned endpoint) is
    # not a removal: the page's resume brings it back, as before.
    phone = Browser(FCM + "phone")
    await store.save(1, phone.subscription)
    await store.remove(1, phone.endpoint)
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        resumed = await client.post("/push/subscribe", json=subscribe_body(phone, resume=True))
        listed = (await client.get("/push/devices")).json()
    assert resumed.status_code == 204 and len(listed) == 1


@pytest.mark.asyncio
async def test_removed_devices_do_not_count_against_the_cap(vapid, store):  # noqa: F811
    # The cap is 3. The newest device is removed and a new one added: the
    # three live ones all stay, the oldest included.
    browsers = [Browser(FCM + str(n)) for n in range(3)]
    added = Browser(FCM + "new")
    async with asgi_client(make_app(vapid, store), headers={"X-User": "1"}) as client:
        for browser in browsers:
            await client.post("/push/subscribe", json=subscribe_body(browser))
        ids = await device_ids(client)
        await client.delete(f"/push/devices/{ids[endpoint_digest(browsers[2].endpoint)]}")
        await client.post("/push/subscribe", json=subscribe_body(added))
        listed = await device_ids(client)
    assert set(listed) == {endpoint_digest(b.endpoint) for b in (browsers[0], browsers[1], added)}


@pytest.mark.asyncio
async def test_an_endpoint_that_moves_to_another_user_starts_afresh(vapid, store):  # noqa: F811
    tablet = Browser(FCM + "family-tablet")
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        app = make_app(vapid, store, sender)
        async with asgi_client(app, headers={"X-User": "1"}) as first:
            await first.post("/push/subscribe", json=subscribe_body(tablet, name="Chrome · Android"))
            (device_id,) = (await device_ids(first)).values()
            await first.patch(f"/push/devices/{device_id}", json={"name": "Alex's tablet"})
            await first.post("/push/test", json={"endpoint": tablet.endpoint})
        async with asgi_client(app, headers={"X-User": "2"}) as second:
            await second.post("/push/subscribe", json=subscribe_body(tablet, name="Chrome · Android"))
            (listed,) = (await second.get("/push/devices")).json()
    assert listed["name"] == "Chrome · Android"
    assert listed["last_sent_at"] is None


# --- one user cannot reach another's devices -----------------------------------


@pytest.mark.asyncio
async def test_another_users_device_cannot_be_renamed_removed_or_tested(vapid, store):  # noqa: F811
    theirs = Browser(FCM + "theirs")
    await store.save(2, theirs.subscription)
    service = PushService()
    async with sender_for(vapid, store, service) as sender:
        app = make_app(vapid, store, sender)
        async with asgi_client(app, headers={"X-User": "2"}) as owner:
            (device_id,) = (await device_ids(owner)).values()
        async with asgi_client(app, headers={"X-User": "1"}) as intruder:
            listed = (await intruder.get("/push/devices")).json()
            renamed = await intruder.patch(f"/push/devices/{device_id}", json={"name": "Mine now"})
            removed = await intruder.delete(f"/push/devices/{device_id}")
            tested = await intruder.post(f"/push/devices/{device_id}/test")
            missing = await intruder.delete(f"/push/devices/{uuid4()}")
        async with asgi_client(app, headers={"X-User": "2"}) as owner:
            (still,) = (await owner.get("/push/devices")).json()
    assert listed == []
    assert renamed.status_code == removed.status_code == tested.status_code == missing.status_code == 404
    assert {r.json()["detail"]["code"] for r in (renamed, removed, tested, missing)} == {"push_device_not_found"}
    assert still["name"] is None and still["id"] == device_id
    assert service.requests == []


@pytest.mark.asyncio
async def test_the_store_renames_and_removes_only_the_users_own_device(store):
    theirs = Browser(FCM + "theirs")
    await store.save(2, theirs.subscription)
    (device,) = await store.devices(2)
    assert await store.rename_device(1, device.id, "Mine now") is None
    assert await store.remove_device(1, device.id) is False
    (still,) = await store.devices(2)
    assert still.name is None
    assert [info.endpoint for info in await store.for_user(2)] == [theirs.endpoint]


@pytest.mark.asyncio
async def test_the_device_routes_need_a_signed_in_user(vapid, store):  # noqa: F811
    device_id = uuid4()
    async with asgi_client(make_app(vapid, store)) as client:
        for method, path in (
            ("GET", "/push/devices"),
            ("PATCH", f"/push/devices/{device_id}"),
            ("DELETE", f"/push/devices/{device_id}"),
        ):
            assert (await client.request(method, path, json={"name": "x"})).status_code == 401


# --- last sent -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_last_sent_moves_only_for_a_device_the_push_service_took(vapid, store, sessions):  # noqa: F811
    phone, broken = Browser(FCM + "phone"), Browser(FCM + "broken")
    await store.save(1, phone.subscription)
    await store.save(1, broken.subscription)
    old = datetime.now(UTC) - timedelta(days=3)
    async with sessions() as session, session.begin():
        await session.execute(update(Device).values(last_sent_at=old))
    async with sender_for(vapid, store, PushService({broken.endpoint: 503})) as sender:
        await sender.send(1, "Coffee is ready")
        await sender.withdraw(1, "coffee")
    devices = {device.endpoint_sha256: device for device in await store.devices(1)}
    assert devices[endpoint_digest(phone.endpoint)].last_sent_at > old
    assert devices[endpoint_digest(broken.endpoint)].last_sent_at.replace(tzinfo=UTC) == old
