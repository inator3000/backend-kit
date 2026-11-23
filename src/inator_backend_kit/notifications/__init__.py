"""Notifications for Inator apps: an in-app inbox behind the bell, each
user's choice of channel per event type, and an outbox worker that delivers
the rest (Web Push and ntfy) with retries, dedupe and quiet hours.

An application declares its events (:class:`EventRegistry`), maps the four
tables from :mod:`.models`, calls :meth:`Notifier.notify` from its producers
inside their own transaction, mounts :func:`create_notifications_router` and
runs :meth:`DeliveryWorker.run_once` and :meth:`Notifier.prune` as periodic
jobs. README "Notifications" has the wiring.
"""

from .events import DELIVERED_CHANNELS, Channel, EventRegistry, NotificationEvent
from .models import (
    NotificationDeliveryMixin,
    NotificationMixin,
    NotificationPreferenceMixin,
    NotificationSettingsMixin,
)
from .ntfy import NtfyConfig, NtfyResult, NtfySender, ntfy_config_from_env
from .quiet import quiet_until
from .router import NotificationsRouterConfig, create_notifications_router
from .service import NotificationTables, Notifier, Page, QuietHours, url_problem
from .worker import DeliveryWorker

__all__ = [
    "DELIVERED_CHANNELS",
    "Channel",
    "DeliveryWorker",
    "EventRegistry",
    "NotificationDeliveryMixin",
    "NotificationEvent",
    "NotificationMixin",
    "NotificationPreferenceMixin",
    "NotificationSettingsMixin",
    "NotificationTables",
    "NotificationsRouterConfig",
    "Notifier",
    "NtfyConfig",
    "NtfyResult",
    "NtfySender",
    "Page",
    "QuietHours",
    "create_notifications_router",
    "ntfy_config_from_env",
    "quiet_until",
    "url_problem",
]
