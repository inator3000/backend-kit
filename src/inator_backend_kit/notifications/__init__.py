"""Notifications for Inator apps: an in-app inbox behind the bell, each
user's choice of channel per event type, and an outbox worker that delivers
the rest (Web Push and ntfy) with retries, dedupe and quiet hours.

An application declares its events (:class:`EventRegistry`), maps the four
tables from :mod:`.models`, calls :meth:`Notifier.notify` from its producers
inside their own transaction, mounts :func:`create_notifications_router` and
runs :meth:`DeliveryWorker.run_once` and :meth:`Notifier.prune` as periodic
jobs; :func:`notifications_for_installation` wires all of that from what the
installation has configured. README "Notifications" has the wiring.
"""

from .daily import (
    DAILY_JOB,
    DEFAULT_DAILY_INTERVAL_SECONDS,
    DailyNotices,
    DailyPrefilter,
    DailyTell,
    due_day,
)
from .errors import (
    NOTIFICATION_DAILY_UNAVAILABLE,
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
    DEFAULT_SEND_AT,
    DailyNoticeSettingsMixin,
    DailyNoticeStateMixin,
    NotificationDeliveryMixin,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
)
from .installation import (
    DEFAULT_DELIVERY_INTERVAL_SECONDS,
    DEFAULT_PRUNE_INTERVAL_SECONDS,
    DELIVERY_JOB,
    PRUNE_JOB,
    InstallationNotifications,
    notifications_for_installation,
    ntfy_sender_from_env,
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
from .quiet import next_quiet_start, quiet_until
from .router import NotificationsRouterConfig, create_notifications_router
from .service import KEEP, NotificationTables, Notifier, NtfyUpdate, Page, QuietHours, url_problem
from .worker import DeliveryWorker

__all__ = [
    "DAILY_JOB",
    "DEFAULT_DAILY_INTERVAL_SECONDS",
    "DEFAULT_SEND_AT",
    "DailyNoticeSettingsMixin",
    "DailyNoticeStateMixin",
    "DailyNotices",
    "DailyPrefilter",
    "DailyTell",
    "NOTIFICATION_DAILY_UNAVAILABLE",
    "due_day",
    "ntfy_sender_from_env",
    "notifications_for_installation",
    "InstallationNotifications",
    "PRUNE_JOB",
    "DELIVERY_JOB",
    "DEFAULT_PRUNE_INTERVAL_SECONDS",
    "DEFAULT_DELIVERY_INTERVAL_SECONDS",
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
    "next_quiet_start",
    "ntfy_policy_from_env",
    "quiet_until",
    "url_problem",
]
