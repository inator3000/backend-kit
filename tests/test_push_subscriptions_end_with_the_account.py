"""What becomes of an account's Web Push subscriptions when its sessions end.

Wired like Thinginator (``_admin_deploy``) with ``push_subscription_model``:
disabling the account, "sign out everywhere" and a password reset forget
the account's subscriptions, so nothing more is sent to its devices; a
password change keeps them (it keeps the calling browser signed in).
"""

from __future__ import annotations

import base64
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from _admin_deploy import (
    PASSWORD,
    Base,
    Deployment,
    User,
    client,
    deploy,
    first_admin,
    invited_user,
    running,
    sqlite_url,
)
from inator_backend_kit.push import (
    PushSender,
    PushSubscriptionInfo,
    SqlAlchemyPushSubscriptionStore,
    UUIDv7PushSubscriptionMixin,
    VapidConfig,
    generate_vapid_keys,
)


class PushSubscription(Base, UUIDv7PushSubscriptionMixin):
    __tablename__ = "push_subscriptions"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def phone(name: str) -> PushSubscriptionInfo:
    key = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return PushSubscriptionInfo(
        f"https://fcm.googleapis.com/fcm/send/{name}", _b64(key), _b64(b"0123456789abcdef")
    )


async def user_id(deployed: Deployment, name: str) -> UUID:
    async with deployed.sessions() as db:
        return (await db.execute(select(User.id).where(User.username == name))).scalar_one()


async def deploy_with_push(tmp_path: Path) -> tuple[Deployment, SqlAlchemyPushSubscriptionStore]:
    deployed = await deploy(sqlite_url(tmp_path), push_subscription_model=PushSubscription)
    return deployed, SqlAlchemyPushSubscriptionStore(deployed.sessions, PushSubscription)


async def delivered_to(store: SqlAlchemyPushSubscriptionStore, user: UUID) -> list[str]:
    """Where a notification to ``user`` is posted."""

    posted: list[str] = []

    def push_service(request: httpx.Request) -> httpx.Response:
        posted.append(request.url.path)
        return httpx.Response(201)

    private, _public = generate_vapid_keys()
    async with httpx.AsyncClient(transport=httpx.MockTransport(push_service)) as http:
        sender = PushSender(VapidConfig(private, "mailto:ops@example.invalid"), store, client=http)
        await sender.send(user, "Lock code changed", "The new code is 4711")
    return posted


@pytest.mark.asyncio
async def test_a_disabled_account_is_sent_nothing(tmp_path: Path) -> None:
    deployed, store = await deploy_with_push(tmp_path)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            await invited_user(deployed, admin, "sam")
            sam, jordan = await user_id(deployed, "sam"), await user_id(deployed, "jordan")
            await store.save(sam, phone("reis-phone"))
            await store.save(jordan, phone("jordans-phone"))

            disabled = await http.post(f"/api/admin/users/{sam}/disable", headers=admin)

            assert disabled.status_code == 200, disabled.text
            assert await delivered_to(store, sam) == []
            assert await delivered_to(store, jordan) == ["/fcm/send/jordans-phone"]
    finally:
        await deployed.engine.dispose()


@pytest.mark.asyncio
async def test_sign_out_everywhere_forgets_the_accounts_devices(tmp_path: Path) -> None:
    deployed, store = await deploy_with_push(tmp_path)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            sam = await invited_user(deployed, admin, "sam")
            sam_id, jordan = await user_id(deployed, "sam"), await user_id(deployed, "jordan")
            await store.save(sam_id, phone("reis-phone"))
            await store.save(jordan, phone("jordans-phone"))

            signed_out = await http.post("/api/auth/revoke-all", headers=sam)

            assert signed_out.status_code == 200, signed_out.text
            assert await delivered_to(store, sam_id) == []
            assert await delivered_to(store, jordan) == ["/fcm/send/jordans-phone"]
    finally:
        await deployed.engine.dispose()


@pytest.mark.asyncio
async def test_a_password_reset_forgets_the_accounts_devices(tmp_path: Path) -> None:
    deployed, store = await deploy_with_push(tmp_path)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            await invited_user(deployed, admin, "sam")
            sam = await user_id(deployed, "sam")
            await store.save(sam, phone("reis-phone"))
            code = (
                await http.post(f"/api/admin/users/{sam}/password-reset", headers=admin)
            ).json()["code"]

            reset = await http.post(
                "/api/auth/password-reset",
                json={"code": code, "new_password": "a brand new password"},
            )

            assert reset.status_code == 204, reset.text
            assert await delivered_to(store, sam) == []
    finally:
        await deployed.engine.dispose()


@pytest.mark.asyncio
async def test_a_password_change_keeps_the_device_it_was_made_on(tmp_path: Path) -> None:
    deployed, store = await deploy_with_push(tmp_path)
    try:
        async with running(deployed), client(deployed.app) as http:
            admin = await first_admin(http)
            sam = await invited_user(deployed, admin, "sam")
            sam_id = await user_id(deployed, "sam")
            await store.save(sam_id, phone("reis-phone"))

            changed = await http.post(
                "/api/auth/password",
                json={"current_password": PASSWORD, "new_password": "a brand new password"},
                headers=sam,
            )

            assert changed.status_code == 204, changed.text
            assert await delivered_to(store, sam_id) == ["/fcm/send/reis-phone"]
    finally:
        await deployed.engine.dispose()
