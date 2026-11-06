"""HTTP routes a PWA subscribes through: the public key, subscribe, unsubscribe
and an optional test notification, all for the signed-in user."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import ConfigDict, Field

from ..api_models import StrictResponseModel
from ..dependency_error_responses import (
    DependencyErrorResponse,
    declare_dependency_error_responses,
)
from ..rate_limit import SlidingWindowRateLimiter
from ..validation import StrictRequestModel
from .sender import PushSender
from .subscriptions import (
    MAX_ENDPOINT_LENGTH,
    PUSH_SERVICE_HOSTS,
    PushSubscriptionInfo,
    PushSubscriptionStore,
    endpoint_problem,
)
from .vapid import VapidConfig

# Stable ``detail.code`` of a refused subscription.
PUSH_SUBSCRIPTION_INVALID = "push_subscription_invalid"

_SUBSCRIPTION_INVALID = DependencyErrorResponse(
    422,
    "The endpoint is not an https URL at a known push service, or the keys are malformed",
    codes=(PUSH_SUBSCRIPTION_INVALID,),
)


class PushKeysIn(StrictRequestModel):
    p256dh: Annotated[str, Field(min_length=1, max_length=128)]
    auth: Annotated[str, Field(min_length=1, max_length=64)]


class PushSubscriptionIn(StrictRequestModel):
    """``PushSubscription.toJSON()`` as the browser gives it."""

    model_config = ConfigDict(populate_by_name=True)

    endpoint: Annotated[str, Field(min_length=1, max_length=MAX_ENDPOINT_LENGTH)]
    expiration_time: int | None = Field(default=None, alias="expirationTime")
    keys: PushKeysIn


class PushUnsubscribeIn(StrictRequestModel):
    endpoint: Annotated[str, Field(min_length=1, max_length=MAX_ENDPOINT_LENGTH)]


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
    ``POST {prefix}/test`` sends the caller a test notification
    (``test_title``, ``test_body``), at most ``test_rate_limit_per_minute``
    times a minute per client.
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


def create_push_router(cfg: PushRouterConfig, *, prefix: str = "/push") -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["push"])
    current_user = Depends(cfg.get_current_user)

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
        await cfg.store.save(cfg.user_id(user), subscription)
        return Response(status_code=204)

    @router.post("/unsubscribe", status_code=204, response_class=Response)
    async def unsubscribe(payload: PushUnsubscribeIn, user: Any = current_user) -> Response:
        # Idempotent, and silent about endpoints of other users.
        await cfg.store.remove(cfg.user_id(user), payload.endpoint)
        return Response(status_code=204)

    declare_dependency_error_responses(subscribe, _SUBSCRIPTION_INVALID)

    if cfg.sender is not None:
        sender = cfg.sender
        limiter = SlidingWindowRateLimiter(
            limit=cfg.test_rate_limit_per_minute,
            detail="Too many test notifications; retry after the Retry-After delay",
        )

        @router.post("/test", response_model=PushTestOut, dependencies=[Depends(limiter)])
        async def test(user: Any = current_user) -> dict[str, int]:
            report = await sender.send(
                cfg.user_id(user), cfg.test_title, cfg.test_body, tag="inator-push-test"
            )
            return {"delivered": report.delivered, "failed": report.failed}

    return router


__all__ = [
    "PUSH_SUBSCRIPTION_INVALID",
    "PushRouterConfig",
    "PushSubscriptionIn",
    "PushUnsubscribeIn",
    "create_push_router",
]
