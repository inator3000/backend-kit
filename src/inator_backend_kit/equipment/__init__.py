"""Equipment: devices an application connects to through installed providers.

A provider (an installed plugin, found by entry point) declares a
:class:`ProviderManifest`: its settings form, capabilities and optional
hooks. The kit stores each piece of equipment through the application's
:class:`EquipmentUnitOfWork` (one transaction per command), checks settings against the manifest, keeps
secret settings out of every answer and log line, and serves the routes of
``create_equipment_router``: list, create, update, delete, connection tests,
diagnostics and live status streams. docs/equipment.md is the contract.

Provisional until fitnessinator3000 runs on it: its first consumer may
still change this API in a minor release (docs/equipment.md § Status).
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
    EquipmentError,
    EquipmentErrorRoute,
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
    TargetedTestingProvider,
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
    EquipmentUnitOfWork,
    EquipmentUnitOfWorkFactory,
    OnEquipmentChange,
    StatusSnapshot,
)
from .sql import (
    EquipmentRecordMixin,
    SQLAlchemyEquipmentRepository,
    SQLAlchemyEquipmentUnitOfWork,
    equipment_unit_of_work_factory,
)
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
    "EquipmentError",
    "EquipmentErrorRoute",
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
    "EquipmentUnitOfWork",
    "EquipmentUnitOfWorkFactory",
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
    "SQLAlchemyEquipmentUnitOfWork",
    "SecretChangeForbidden",
    "StatusSnapshot",
    "TargetedTestingProvider",
    "TestUnsupported",
    "TestingProvider",
    "ValidatingProvider",
    "create_equipment_router",
    "equipment_unit_of_work_factory",
    "scrub_secrets",
]
