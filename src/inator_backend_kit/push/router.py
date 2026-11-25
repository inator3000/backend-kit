"""HTTP routes a PWA subscribes through: the public key, subscribe, unsubscribe,
an optional test notification and, with a device store, the user's device list
(rename, remove, a test each), all for the signed-in user."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from pydantic import AfterValidator, ConfigDict, Field

from ..api_models import StrictResponseModel
from ..dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from ..rate_limit import SlidingWindowRateLimiter
from ..validation import StrictRequestModel
from .sender import PushSender
from .subscriptions import (
    MAX_DEVICE_NAME_LENGTH,
    MAX_ENDPOINT_LENGTH,
    PUSH_SERVICE_HOSTS,
    PushDevice,
    PushDeviceStore,
    PushSubscriptionInfo,
    PushSubscriptionStore,
    clean_device_name,
    endpoint_problem,
)
from .vapid import VapidConfig

# Stable ``detail.code`` of a refused subscription.
PUSH_SUBSCRIPTION_INVALID = "push_subscription_invalid"
# A page re-sent (``resume``) the subscription of a device removed from the list.
PUSH_SUBSCRIPTION_REMOVED = "push_subscription_removed"
# The device or endpoint is not one of the caller's.
PUSH_DEVICE_NOT_FOUND = "push_device_not_found"

_SUBSCRIPTION_INVALID = DependencyErrorResponse(
    422,
    "The endpoint is not an https URL at a known push service, or the keys are malformed",
    codes=(PUSH_SUBSCRIPTION_INVALID,),
)
_SUBSCRIPTION_REMOVED = DependencyErrorResponse(
    409,
    "This device was removed from the device list; turn notifications on to add it again",
    codes=(PUSH_SUBSCRIPTION_REMOVED,),
)
_DEVICE_NOT_FOUND = DependencyErrorResponse(
    404, "No such device of the signed-in user", codes=(PUSH_DEVICE_NOT_FOUND,)
)


def _device_name(value: str | None) -> str | None:
    return None if value is None else clean_device_name(value)


def _required_device_name(value: str) -> str:
    cleaned = clean_device_name(value)
    if cleaned is None:
        raise ValueError("a device name cannot be blank")
    return cleaned


# Room for the spaces cleaning removes; the cleaned name is held to the limit.
_RAW_NAME = Field(max_length=4 * MAX_DEVICE_NAME_LENGTH)


class PushKeysIn(StrictRequestModel):
    p256dh: Annotated[str, Field(min_length=1, max_length=128)]
    auth: Annotated[str, Field(min_length=1, max_length=64)]


class PushSubscriptionIn(StrictRequestModel):
    """``PushSubscription.toJSON()`` as the browser gives it."""

    model_config = ConfigDict(populate_by_name=True)

    endpoint: Annotated[str, Field(min_length=1, max_length=MAX_ENDPOINT_LENGTH)]
    expiration_time: int | None = Field(default=None, alias="expirationTime")
    keys: PushKeysIn
    # What the browser calls itself ("Chrome · Android"); kept only while the
    # device has no name, so a rename stays.
    name: Annotated[str | None, _RAW_NAME, AfterValidator(_device_name)] = None
    # The page re-sending the subscription it holds, not a user turning
    # notifications on: a device removed from the list stays removed (409).
    resume: bool = False


class PushUnsubscribeIn(StrictRequestModel):
    endpoint: Annotated[str, Field(min_length=1, max_length=MAX_ENDPOINT_LENGTH)]


class PushTestIn(StrictRequestModel):
    """The device to test: the endpoint the page's browser holds."""

    endpoint: Annotated[str, Field(min_length=1, max_length=MAX_ENDPOINT_LENGTH)]


class PushDeviceRenameIn(StrictRequestModel):
    name: Annotated[str, _RAW_NAME, AfterValidator(_required_device_name)]


class PushDeviceOut(StrictResponseModel):
    """One of the caller's devices. ``endpoint_sha256`` is the SHA-256 (hex)
    of its endpoint, so a page finds its own device without sending one."""

    id: UUID
    name: str | None
    created_at: datetime
    last_sent_at: datetime | None
    endpoint_sha256: str


class VapidPublicKeyOut(StrictResponseModel):
    public_key: str


class PushTestOut(StrictResponseModel):
    delivered: int
    failed: int


@dataclass(frozen=True)
class PushRouterConfig:
    """Glue between the push routes and one application.

    ``get_current_user`` is the app's FastAPI dependency for the signed-in
    user, ``user_id`` maps that user to the store's key. With a ``sender``,
    ``POST {prefix}/test`` sends a test notification (``test_title``,
    ``test_body``) to the device whose endpoint it is given, at most
    ``test_rate_limit_per_minute`` times a minute per client. With a
    :class:`PushDeviceStore` (the reference store is one) the device routes
    are mounted too.
    """

    vapid: VapidConfig
    store: PushSubscriptionStore[Any]
    get_current_user: Callable[..., Any]
    user_id: Callable[[Any], Any] = lambda user: user.id
    allowed_hosts: tuple[str, ...] = PUSH_SERVICE_HOSTS
    sender: PushSender[Any] | None = None
    test_title: str = "Notifications are on"
    test_body: str = "This device will get notifications."
    test_rate_limit_per_minute: int = 6


def _invalid(message: str) -> HTTPException:
    return HTTPException(422, {"code": PUSH_SUBSCRIPTION_INVALID, "message": message})


def _not_found() -> HTTPException:
    return HTTPException(
        404, {"code": PUSH_DEVICE_NOT_FOUND, "message": "No such device of the signed-in user"}
    )


def _device_out(device: PushDevice) -> dict[str, Any]:
    return {
        "id": device.id,
        "name": device.name,
        "created_at": device.created_at,
        "last_sent_at": device.last_sent_at,
        "endpoint_sha256": device.endpoint_sha256,
    }


def create_push_router(cfg: PushRouterConfig, *, prefix: str = "/push") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["push"])
    current_user = Depends(cfg.get_current_user)
    devices = cfg.store if isinstance(cfg.store, PushDeviceStore) else None

    @router.get("/vapid-public-key", response_model=VapidPublicKeyOut)
    async def vapid_public_key(user: Any = current_user) -> dict[str, str]:
        return {"public_key": cfg.vapid.public_key}

    @router.post("/subscribe", status_code=204, response_class=Response)
    async def subscribe(payload: PushSubscriptionIn, user: Any = current_user) -> Response:
        problem = endpoint_problem(payload.endpoint, cfg.allowed_hosts)
        subscription = PushSubscriptionInfo(
            payload.endpoint, payload.keys.p256dh, payload.keys.auth
        )
        problem = problem or subscription.key_problem()
        if problem is not None:
            raise _invalid(problem)
        if devices is None:
            await cfg.store.save(cfg.user_id(user), subscription)
        elif not await devices.save_device(
            cfg.user_id(user), subscription, name=payload.name, resume=payload.resume
        ):
            raise HTTPException(
                409,
                {
                    "code": PUSH_SUBSCRIPTION_REMOVED,
                    "message": "This device was removed from the device list",
                },
            )
        return Response(status_code=204)

    @router.post("/unsubscribe", status_code=204, response_class=Response)
    async def unsubscribe(payload: PushUnsubscribeIn, user: Any = current_user) -> Response:
        # Idempotent, and silent about endpoints of other users.
        await cfg.store.remove(cfg.user_id(user), payload.endpoint)
        return Response(status_code=204)

    declare_dependency_error_responses(
        subscribe, _SUBSCRIPTION_INVALID, *((_SUBSCRIPTION_REMOVED,) if devices else ())
    )

    if devices is not None:

        @router.get("/devices", response_model=list[PushDeviceOut])
        async def list_devices(user: Any = current_user) -> list[dict[str, Any]]:
            return [_device_out(device) for device in await devices.devices(cfg.user_id(user))]

        # The store checks the device is the caller's: None / False is 404.
        @router.patch("/devices/{device_id}", response_model=PushDeviceOut)
        async def rename_device(
            device_id: UUID, payload: PushDeviceRenameIn, user: Any = current_user
        ) -> dict[str, Any]:
            renamed = await devices.rename_device(cfg.user_id(user), device_id, payload.name)
            if renamed is None:
                raise _not_found()
            return _device_out(renamed)

        @router.delete("/devices/{device_id}", status_code=204, response_class=Response)
        async def remove_device(device_id: UUID, user: Any = current_user) -> Response:
            # Not idempotent: a second remove is 404 (the device is no longer listed).
            if not await devices.remove_device(cfg.user_id(user), device_id):
                raise _not_found()
            return Response(status_code=204)

        declare_dependency_error_responses(rename_device, _DEVICE_NOT_FOUND)
        declare_dependency_error_responses(remove_device, _DEVICE_NOT_FOUND)

    if cfg.sender is not None:
        sender = cfg.sender
        limiter = SlidingWindowRateLimiter(
            limit=cfg.test_rate_limit_per_minute,
            detail="Too many test notifications; retry after the Retry-After delay",
        )

        async def send_test(user: Any, endpoint: str | None) -> dict[str, int]:
            report = await sender.send(
                cfg.user_id(user),
                cfg.test_title,
                cfg.test_body,
                tag="inator-push-test",
                endpoint=endpoint,
            )
            if endpoint is not None and not report.results:
                raise _not_found()
            return {"delivered": report.delivered, "failed": report.failed}

        @router.post("/test", response_model=PushTestOut, dependencies=[Depends(limiter)])
        async def test(
            payload: Annotated[PushTestIn | None, Body()] = None, user: Any = current_user
        ) -> dict[str, int]:
            # Without a body (a UI kit before 2.15.0), every device of the caller.
            return await send_test(user, payload.endpoint if payload is not None else None)

        declare_dependency_error_responses(test, _DEVICE_NOT_FOUND)

        if devices is not None:

            @router.post(
                "/devices/{device_id}/test",
                response_model=PushTestOut,
                dependencies=[Depends(limiter)],
            )
            async def test_device(device_id: UUID, user: Any = current_user) -> dict[str, int]:
                # The endpoint is the store's to know: the device's, if it is the caller's.
                for device in await devices.devices(cfg.user_id(user)):
                    if device.id == device_id:
                        return await send_test(user, device.endpoint)
                raise _not_found()

            declare_dependency_error_responses(test_device, _DEVICE_NOT_FOUND)

    return router


__all__ = [
    "PUSH_DEVICE_NOT_FOUND",
    "PUSH_SUBSCRIPTION_INVALID",
    "PUSH_SUBSCRIPTION_REMOVED",
    "PushDeviceOut",
    "PushDeviceRenameIn",
    "PushRouterConfig",
    "PushSubscriptionIn",
    "PushTestIn",
    "PushUnsubscribeIn",
    "create_push_router",
]
