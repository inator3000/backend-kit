"""Notifications for Inator apps: an in-app inbox behind the bell, each
user's choice of channel per event type, and an outbox worker that delivers
the rest (Web Push and ntfy) with retries, dedupe and quiet hours.

An application declares its events (:class:`EventRegistry`), maps the four
tables from :mod:`.models`, calls :meth:`Notifier.notify` from its producers
inside their own transaction, mounts :func:`create_notifications_router` and
runs :meth:`DeliveryWorker.run_once` and :meth:`Notifier.prune` as periodic
jobs. README "Notifications" has the wiring.
"""

from .errors import (
    NOTIFICATION_ERROR_CATALOG,
    NOTIFICATION_INVALID_CURSOR,
    NOTIFICATION_INVALID_NTFY,
    NOTIFICATION_INVALID_QUIET_HOURS,
    NOTIFICATION_NOT_FOUND,
    NOTIFICATION_NTFY_NOT_SET,
    NOTIFICATION_UNKNOWN_CHANNEL,
    NOTIFICATION_UNKNOWN_EVENT,
    NotificationError,
)
from .events import CHANNEL_LABELS, DELIVERED_CHANNELS, Channel, EventRegistry, NotificationEvent
from .models import (
    NotificationDeliveryMixin,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
)
from .ntfy import (
    MAX_NTFY_TOKEN_LENGTH,
    MAX_NTFY_URL_LENGTH,
    NTFY_PUBLIC_SERVER,
    NtfyResult,
    NtfySender,
    NtfyTarget,
    ntfy_policy_from_env,
)
from .quiet import quiet_until
from .router import NotificationsRouterConfig, create_notifications_router
from .service import KEEP, NotificationTables, Notifier, NtfyUpdate, Page, QuietHours, url_problem
from .worker import DeliveryWorker

__all__ = [
    "CHANNEL_LABELS",
    "DELIVERED_CHANNELS",
    "KEEP",
    "MAX_NTFY_TOKEN_LENGTH",
    "MAX_NTFY_URL_LENGTH",
    "NOTIFICATION_ERROR_CATALOG",
    "NOTIFICATION_INVALID_CURSOR",
    "NOTIFICATION_INVALID_NTFY",
    "NOTIFICATION_INVALID_QUIET_HOURS",
    "NOTIFICATION_NOT_FOUND",
    "NOTIFICATION_NTFY_NOT_SET",
    "NTFY_PUBLIC_SERVER",
    "NOTIFICATION_UNKNOWN_CHANNEL",
    "NOTIFICATION_UNKNOWN_EVENT",
    "Channel",
    "DeliveryWorker",
    "EventRegistry",
    "NotificationDeliveryMixin",
    "NotificationError",
    "NotificationEvent",
    "NotificationMixin",
    "NotificationPreferenceMixin",
    "NotificationSettingsMixin",
    "NotificationTables",
    "NotificationsRouterConfig",
    "Notifier",
    "NtfyResult",
    "NtfySender",
    "NtfyTarget",
    "NtfyUpdate",
    "Page",
    "QuietHours",
    "create_notifications_router",
    "ntfy_policy_from_env",
    "quiet_until",
    "url_problem",
]
