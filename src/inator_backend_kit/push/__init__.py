"""Web Push for Inator PWAs: VAPID keys, a subscription store port, a sender
that shows, replaces and withdraws notifications by tag, and the routes a
browser subscribes through.

Needs the ``push`` extra (``inator-backend-kit[push]``). The browser half is
the UI kit's service worker and ``usePushNotifications``; README "Web Push"
has the wiring and the platform limits.
"""

from .models import (
    DEFAULT_MAX_SUBSCRIPTIONS_PER_USER,
    IntegerPushSubscriptionMixin,
    SqlAlchemyPushSubscriptionStore,
    UUIDv7PushSubscriptionMixin,
)
from .router import (
    PUSH_SUBSCRIPTION_INVALID,
    PushRouterConfig,
    create_push_router,
)
from .sender import (
    DEFAULT_TTL_SECONDS,
    DEFAULT_WITHDRAW_TTL_SECONDS,
    MAX_PAYLOAD_BYTES,
    PUSH_PAYLOAD_VERSION,
    PushOutcome,
    PushPayloadTooLarge,
    PushReport,
    PushResult,
    PushSender,
    Urgency,
)
from .subscriptions import (
    PUSH_SERVICE_HOSTS,
    SILENT_PUSH_INTOLERANT_HOSTS,
    PushSubscriptionInfo,
    PushSubscriptionStore,
    endpoint_problem,
)
from .vapid import (
    VAPID_PRIVATE_KEY_ENV,
    VAPID_SUBJECT_ENV,
    VapidConfig,
    generate_vapid_keys,
    vapid_config_from_env,
)

__all__ = [
    "DEFAULT_MAX_SUBSCRIPTIONS_PER_USER",
    "DEFAULT_TTL_SECONDS",
    "DEFAULT_WITHDRAW_TTL_SECONDS",
    "IntegerPushSubscriptionMixin",
    "MAX_PAYLOAD_BYTES",
    "PUSH_PAYLOAD_VERSION",
    "PUSH_SERVICE_HOSTS",
    "PUSH_SUBSCRIPTION_INVALID",
    "PushOutcome",
    "PushPayloadTooLarge",
    "PushReport",
    "PushResult",
    "PushRouterConfig",
    "PushSender",
    "PushSubscriptionInfo",
    "PushSubscriptionStore",
    "SILENT_PUSH_INTOLERANT_HOSTS",
    "SqlAlchemyPushSubscriptionStore",
    "UUIDv7PushSubscriptionMixin",
    "Urgency",
    "VAPID_PRIVATE_KEY_ENV",
    "VAPID_SUBJECT_ENV",
    "VapidConfig",
    "create_push_router",
    "endpoint_problem",
    "generate_vapid_keys",
    "vapid_config_from_env",
]
