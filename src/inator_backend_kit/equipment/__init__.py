"""Equipment: devices an application connects to through installed providers.

A provider (an installed plugin, found by entry point) declares a
:class:`ProviderManifest`: its settings form, capabilities and optional
hooks. The kit stores each piece of equipment through the application's
:class:`EquipmentRepository`, checks settings against the manifest, keeps
secret settings out of every answer and log line, and serves the routes of
``create_equipment_router``: list, create, update, delete, connection tests,
diagnostics and live status streams. docs/equipment.md is the contract.
"""

from .config import CONFIG_MAX_BYTES, SECRET_MASK, scrub_secrets
from .errors import (
    EQUIPMENT_CONFIG_INVALID,
    EQUIPMENT_ERROR_CATALOG,
    EQUIPMENT_NOT_FOUND,
    EQUIPMENT_PROVIDER_UNAVAILABLE,
    EQUIPMENT_PROVIDER_UNKNOWN,
    EQUIPMENT_SECRET_FORBIDDEN,
    EQUIPMENT_TEST_UNSUPPORTED,
    EquipmentConfigError,
    EquipmentNotFound,
    ProviderUnavailable,
    ProviderUnknown,
    SecretChangeForbidden,
    TestUnsupported,
)
from .http import EquipmentRouterConfig, create_equipment_router
from .manifest import ConfigField, FieldOption, FieldType, ProviderManifest
from .providers import (
    ConnectionTestResult,
    EquipmentProvider,
    ProviderRegistry,
    RedactingProvider,
    TestingProvider,
    ValidatingProvider,
)
from .service import (
    ChangeKind,
    EquipmentChange,
    EquipmentContent,
    EquipmentRecord,
    EquipmentRepository,
    EquipmentService,
    OnEquipmentChange,
)
from .sql import EquipmentRecordMixin, SQLAlchemyEquipmentRepository
from .state import (
    DiagnosticEvent,
    EquipmentState,
    EquipmentStateHub,
    EquipmentStateSource,
    EventDirection,
    EventLevel,
    Health,
)

__all__ = [
    "CONFIG_MAX_BYTES",
    "EQUIPMENT_CONFIG_INVALID",
    "EQUIPMENT_ERROR_CATALOG",
    "EQUIPMENT_NOT_FOUND",
    "EQUIPMENT_PROVIDER_UNAVAILABLE",
    "EQUIPMENT_PROVIDER_UNKNOWN",
    "EQUIPMENT_SECRET_FORBIDDEN",
    "EQUIPMENT_TEST_UNSUPPORTED",
    "SECRET_MASK",
    "ChangeKind",
    "ConfigField",
    "ConnectionTestResult",
    "DiagnosticEvent",
    "EquipmentChange",
    "EquipmentConfigError",
    "EquipmentContent",
    "EquipmentNotFound",
    "EquipmentProvider",
    "EquipmentRecord",
    "EquipmentRecordMixin",
    "EquipmentRepository",
    "EquipmentRouterConfig",
    "EquipmentService",
    "EquipmentState",
    "EquipmentStateHub",
    "EquipmentStateSource",
    "EventDirection",
    "EventLevel",
    "FieldOption",
    "FieldType",
    "Health",
    "OnEquipmentChange",
    "ProviderManifest",
    "ProviderRegistry",
    "ProviderUnavailable",
    "ProviderUnknown",
    "RedactingProvider",
    "SQLAlchemyEquipmentRepository",
    "SecretChangeForbidden",
    "TestUnsupported",
    "TestingProvider",
    "ValidatingProvider",
    "create_equipment_router",
    "scrub_secrets",
]
