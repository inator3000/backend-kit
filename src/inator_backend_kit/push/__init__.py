"""Web Push for Inator PWAs: VAPID keys, a subscription store port, a sender
that shows, replaces and withdraws notifications by tag, and the routes a
browser subscribes through.

Needs the ``push`` extra (``inator-backend-kit[push]``). The browser half is
the UI kit's service worker and ``usePushNotifications``; README "Web Push"
has the wiring and the platform limits.
"""

from .installation import (
    LOCAL_VAPID_SUBJECT,
    VAPID_KEY_FILE_ENV,
    VAPID_KEY_FILE_NAME,
    InstallationPush,
    ensure_vapid_key_file,
    push_for_installation,
    vapid_config_for_installation,
    vapid_key_path,
)
from .models import (
    DEFAULT_MAX_SUBSCRIPTIONS_PER_USER,
    IntegerPushSubscriptionMixin,
    SqlAlchemyPushSubscriptionStore,
    UUIDv7PushSubscriptionMixin,
)
from .router import (
    PUSH_DEVICE_NOT_FOUND,
    PUSH_SUBSCRIPTION_INVALID,
    PUSH_SUBSCRIPTION_REMOVED,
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
    MAX_DEVICE_NAME_LENGTH,
    PUSH_SERVICE_HOSTS,
    SILENT_PUSH_INTOLERANT_HOSTS,
    PushDevice,
    PushDeviceStore,
    PushSubscriptionInfo,
    PushSubscriptionStore,
    clean_device_name,
    endpoint_digest,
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
    "vapid_key_path",
    "vapid_config_for_installation",
    "push_for_installation",
    "ensure_vapid_key_file",
    "InstallationPush",
    "VAPID_KEY_FILE_NAME",
    "VAPID_KEY_FILE_ENV",
    "LOCAL_VAPID_SUBJECT",
    "DEFAULT_MAX_SUBSCRIPTIONS_PER_USER",
    "DEFAULT_TTL_SECONDS",
    "DEFAULT_WITHDRAW_TTL_SECONDS",
    "IntegerPushSubscriptionMixin",
    "MAX_DEVICE_NAME_LENGTH",
    "MAX_PAYLOAD_BYTES",
    "PUSH_PAYLOAD_VERSION",
    "PUSH_SERVICE_HOSTS",
    "PUSH_DEVICE_NOT_FOUND",
    "PUSH_SUBSCRIPTION_INVALID",
    "PUSH_SUBSCRIPTION_REMOVED",
    "PushDevice",
    "PushDeviceStore",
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
    "clean_device_name",
    "create_push_router",
    "endpoint_digest",
    "endpoint_problem",
    "generate_vapid_keys",
    "vapid_config_from_env",
]
