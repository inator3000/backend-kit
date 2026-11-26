from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest


PACKAGE_ROOT = Path(__file__).parents[1]

PURE_MODULE_EXPORTS = {
    "agent_credentials": (
        "DEFAULT_MAX_TOKEN_LENGTH",
        "ISSUED_SECRET_LENGTH",
        "AgentCredentialPolicy",
        "AgentCredentialRepository",
        "AgentCredentialRow",
        "AgentCredentialState",
        "AgentCredentials",
        "AuthenticatedAgentCredential",
        "IssuedAgentCredential",
        "credential_state",
    ),
    "models": (
        "AuthUserMixin",
        "InviteCodeMixin",
        "ApiTokenMixin",
        "UUIDv7AuthUserMixin",
        "UUIDv7InviteCodeMixin",
        "UUIDv7ApiTokenMixin",
        "IntegerBrowserSessionMixin",
        "UUIDv7BrowserSessionMixin",
        "IntegerPrimaryKeyMixin",
        "UUIDv7PrimaryKeyMixin",
        "CreatedAtMixin",
        "UpdatedAtMixin",
        "SoftDeleteMixin",
        "WorkspaceMixin",
        "IntegerUserWorkspaceMixin",
        "UUIDv7UserWorkspaceMixin",
        "IntegerWorkspaceMembershipMixin",
        "UUIDv7WorkspaceMembershipMixin",
        "WorkspaceOwnedMixin",
        "IntegerActorAuditMixin",
        "UUIDv7ActorAuditMixin",
        "IntegerDeletedByMixin",
        "UUIDv7DeletedByMixin",
        "integer_foreign_key",
        "uuid7_foreign_key",
    ),
    "ids": (
        "EntityId",
        "EntityIdKind",
        "EntityIdParser",
        "InvalidEntityId",
        "parse_entity_id",
        "entity_id_parser_for_model",
        "uuid7",
        "uuid7_milliseconds",
    ),
    "audit": (
        "ACTOR_ID_INFO_KEY",
        "WORKSPACE_ID_INFO_KEY",
        "AuditOperation",
        "AuditRowContext",
        "WorkspaceAuditConfig",
        "DEFAULT_WORKSPACE_AUDIT_CONFIG",
        "bind_audit_context",
        "clear_audit_context",
        "make_workspace_audit_guard",
        "install_workspace_audit_guard",
        "remove_workspace_audit_guard",
    ),
    "database": (
        "AsyncSessionBundle",
        "DEFAULT_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS",
        "DEFAULT_STATEMENT_TIMEOUT_SECONDS",
        "EngineConfig",
        "create_async_session_bundle",
        "engine_config_from_env",
    ),
    "database_errors": ("is_unique_violation",),
    "database_locale": ("case_folding_problem", "unicode_case_folding_problem"),
    "database_observability": (
        "PoolPressureConfig",
        "PoolPressureMonitor",
        "install_pool_pressure_logging",
    ),
    "postgres_release": (
        "PostgresConnectionFactory",
        "PostgresReleaseCleanupError",
        "PostgresReleaseConnection",
        "PostgresReleaseCursor",
        "PostgresReleaseHarness",
        "PostgresTemporaryDatabasePolicy",
    ),
    "postgres_release_gate": (
        "AssertRevision",
        "CheckMigrations",
        "ConcurrentEntrypoints",
        "Downgrade",
        "ExpectCheckFailure",
        "ExpectDowngradeFailure",
        "ExpectEntrypointFailure",
        "ExpectRejected",
        "ExpectUpgradeFailure",
        "PostgresReleaseGate",
        "RELEASE_GATE_ADMIN_PASSWORD",
        "RELEASE_GATE_ADMIN_USERNAME",
        "RELEASE_GATE_HOSTS",
        "ReleaseGateError",
        "ReleaseGateReport",
        "ReleaseGateStep",
        "ReleaseRevisions",
        "ReleaseScenario",
        "RunEntrypoint",
        "SameSchemaAs",
        "SchemaSignature",
        "Step",
        "Upgrade",
        "describe_schema_difference",
        "release_gate_harness",
    ),
    "datetimes": (
        "IANA_TIMEZONE_ALIASES",
        "IanaTimezoneName",
        "TimezoneLike",
        "InvalidTimezoneError",
        "as_utc",
        "is_expired",
        "canonical_timezone_name",
        "iana_timezone",
        "local_day_utc_bounds",
        "local_month_utc_bounds",
        "local_year_utc_bounds",
    ),
    "pagination": (
        "CursorValue",
        "CursorValueType",
        "SortDirection",
        "CursorError",
        "CursorNamespaceMismatch",
        "CursorSortMismatch",
        "CursorVersionMismatch",
        "CursorShapeMismatch",
        "CursorCodec",
        "CursorPage",
        "CountedCursorPage",
        "build_cursor_page",
        "build_counted_cursor_page",
        "make_page_size_dependency",
        "keyset_predicate",
        "keyset_order_by",
        "apply_keyset",
    ),
    "errors": (
        "ApplicationError",
        "ConflictError",
        "ErrorKind",
        "ErrorParam",
        "ForbiddenError",
        "InsufficientStorageError",
        "InvalidInputError",
        "NotFoundError",
        "ServiceError",
        "UnavailableError",
    ),
    "application_models": (
        "StrictResponseModel",
        "OrmResponseModel",
    ),
    "context": (
        "OperationAuthKind",
        "OperationContext",
    ),
    "readiness": (
        "NotReady",
        "ReadinessCheck",
    ),
    "background_workers": (
        "BACKGROUND_WORKER_DOWN",
        "BackgroundWorker",
        "PERIODIC_JOB_NOT_STARTED",
        "PeriodicJob",
        "SupervisedWorkers",
    ),
    "serving": (
        "DEFAULT_GRACEFUL_SHUTDOWN_SECONDS",
        "app_starter",
        "serve_app",
    ),
    "env": (
        "FALSE_VALUES",
        "TRUE_VALUES",
        "env_bool",
        "env_int",
        "env_seconds",
        "parse_bool",
        "required_env",
    ),
    "disk_space": (
        "DEFAULT_DISK_RESERVE_BYTES",
        "DISK_RESERVE_BYTES_ENV",
        "INSUFFICIENT_STORAGE",
        "DiskSpaceGuard",
        "FilesystemStats",
        "disk_reserve_bytes_from_env",
    ),
    "uow": (
        "UnitOfWork",
        "SQLAlchemyUnitOfWork",
        "SQLAlchemyUnitOfWorkFactory",
        "close_clean_read_transaction",
    ),
    "architecture_testing": (
        "ArchitectureViolation",
        "HttpCompositionPolicy",
        "HttpEndpointDefinition",
        "ImportBoundaryPolicy",
        "ImportCyclePolicy",
        "RouteAdapterPolicy",
        "TransactionBoundary",
        "assert_no_architecture_violations",
        "find_http_composition_violations",
        "find_http_endpoint_definitions",
        "find_import_boundary_violations",
        "find_import_cycle_violations",
        "find_route_adapter_violations",
        "find_transaction_boundaries",
        "find_transaction_boundary_violations",
    ),
    "secret_storage": (
        "DEFAULT_KEYRING_FILE",
        "KEYRING_FILE_ENV",
        "AssociatedData",
        "Keyring",
        "KeyringFile",
        "SecretStorageError",
        "SecretStorageFormat",
        "add_keyring_key",
        "header_and_purpose",
        "initialize_keyring_file",
        "keyring_file_lock",
        "keyring_path_from_env",
        "read_keyring",
        "write_keyring_file",
    ),
    "secret_columns": (
        "CellCheck",
        "EncryptedText",
        "SecretCell",
        "SecretColumns",
        "encrypted_columns",
        "encryption_revision_reached",
        "ensure_database_keyring",
        "lock_secret_tables",
        "run_secret_storage_command",
        "transform_secret_rows",
        "verify_keyring_sample",
    ),
}


def _run_fresh_process(
    source: str,
    *,
    timeout_seconds: float = 15,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", source],
            cwd=PACKAGE_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(
            f"fresh process hung for more than {timeout_seconds} seconds\n"
            f"stdout:\n{exc.stdout or ''}\n"
            f"stderr:\n{exc.stderr or ''}"
        )
    assert result.returncode == 0, (
        f"fresh process failed with exit code {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return result


def _transport_import_assertion() -> str:
    return """
transport_modules = sorted(
    name
    for name in sys.modules
    if name == "fastapi"
    or name.startswith("fastapi.")
    or name == "starlette"
    or name.startswith("starlette.")
)
assert transport_modules == [], transport_modules
"""


def test_bare_package_import_is_pure_and_lazy_in_a_fresh_process() -> None:
    _run_fresh_process(
        f"""
import sys
import inator_backend_kit

kit_modules = sorted(
    name for name in sys.modules if name.startswith("inator_backend_kit")
)
assert kit_modules == ["inator_backend_kit"], kit_modules
{_transport_import_assertion()}
"""
    )


# The contract is that pure modules never pull in the HTTP transport; which
# other kit modules they load is an implementation detail.
@pytest.mark.parametrize("module_name", tuple(PURE_MODULE_EXPORTS))
def test_direct_pure_module_import_does_not_load_transport(
    module_name: str,
) -> None:
    _run_fresh_process(
        f"""
import importlib
import sys

importlib.import_module("inator_backend_kit.{module_name}")
{_transport_import_assertion()}
"""
    )


def test_package_level_pure_imports_do_not_load_transport() -> None:
    pure_exports = tuple(
        export_name
        for export_names in PURE_MODULE_EXPORTS.values()
        for export_name in export_names
    )
    import_statement = (
        "from inator_backend_kit import (" + ", ".join(pure_exports) + ")"
    )
    _run_fresh_process(
        f"""
import sys

{import_statement}
{_transport_import_assertion()}
"""
    )


@pytest.mark.parametrize(
    "import_statement",
    (
        "from inator_backend_kit.database_errors import is_unique_violation",
        "from inator_backend_kit import is_unique_violation",
    ),
)
def test_unique_violation_classifier_import_is_transport_free(
    import_statement: str,
) -> None:
    _run_fresh_process(
        f"""
import sqlite3
import sys

from sqlalchemy.exc import IntegrityError

{import_statement}
error = IntegrityError(
    "INSERT",
    {{}},
    sqlite3.IntegrityError("UNIQUE constraint failed: records.name"),
)
assert is_unique_violation(error) is True
{_transport_import_assertion()}
"""
    )


def test_pure_submodules_remain_available_from_the_package_facade() -> None:
    module_names = tuple(PURE_MODULE_EXPORTS)
    import_statement = (
        "from inator_backend_kit import (" + ", ".join(module_names) + ")"
    )
    identity_assertions = "\n".join(
        (
            f"assert {module_name} is importlib.import_module("
            f'"inator_backend_kit.{module_name}")'
        )
        for module_name in module_names
    )
    _run_fresh_process(
        f"""
import importlib
import sys

{import_statement}
{identity_assertions}
{_transport_import_assertion()}
"""
    )


def test_pagination_transport_adapters_import_fastapi_only_when_needed() -> None:
    _run_fresh_process(
        f"""
import inspect
import sys

from inator_backend_kit.pagination import CursorCodec, make_page_size_dependency

codec = CursorCodec(namespace="items", sort="id_desc", key_types=(int,))
cursor = codec.encode(7)
assert codec.decode_or_422(cursor) == (7,)
{_transport_import_assertion()}

try:
    codec.decode_or_422("invalid")
except Exception as exc:
    from fastapi import HTTPException
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 422
    assert exc.detail == {{
        "code": "invalid_cursor",
        "message": "The page cursor is invalid or belongs to another listing",
    }}
else:
    raise AssertionError("invalid cursor did not raise")

dependency = make_page_size_dependency(default=25, minimum=5, maximum=80)
parameter = inspect.signature(dependency).parameters["limit"]
assert parameter.default.default == 25
assert any(getattr(item, "ge", None) == 5 for item in parameter.default.metadata)
assert any(getattr(item, "le", None) == 80 for item in parameter.default.metadata)
assert dependency(40) == 40
"""
    )


@pytest.mark.parametrize("iteration", range(10))
@pytest.mark.parametrize("import_style", ("facade", "direct"))
def test_models_and_migrations_concurrent_imports_do_not_deadlock(
    import_style: str,
    iteration: int,
) -> None:
    del iteration
    operation = (
        """
def import_models():
    return getattr(inator_backend_kit, "AuthUserMixin")

def import_migrations():
    return getattr(inator_backend_kit, "AlembicMigrationRuntime")
"""
        if import_style == "facade"
        else """
def import_models():
    return importlib.import_module("inator_backend_kit.models")

def import_migrations():
    return importlib.import_module("inator_backend_kit.migrations")
"""
    )
    expected_assertions = (
        """
assert results["models"].__module__ == "inator_backend_kit.models"
assert results["migrations"].__module__ == "inator_backend_kit.migrations"
"""
        if import_style == "facade"
        else """
assert results["models"].__name__ == "inator_backend_kit.models"
assert results["migrations"].__name__ == "inator_backend_kit.migrations"
"""
    )
    _run_fresh_process(
        f"""
import importlib
import threading

import inator_backend_kit

barrier = threading.Barrier(2)
results = {{}}

{operation}

def run(name, operation):
    barrier.wait()
    results[name] = operation()

models_thread = threading.Thread(
    target=run,
    args=("models", import_models),
)
migrations_thread = threading.Thread(
    target=run,
    args=("migrations", import_migrations),
)
models_thread.start()
migrations_thread.start()
models_thread.join()
migrations_thread.join()

{expected_assertions}
""",
        timeout_seconds=8,
    )


def test_public_exports_are_unique_and_resolvable() -> None:
    import inator_backend_kit

    assert len(set(inator_backend_kit.__all__)) == len(inator_backend_kit.__all__)
    assert set(inator_backend_kit.__all__) == set(inator_backend_kit._EXPORTS)
    assert set(inator_backend_kit._EXPORTS).isdisjoint(
        inator_backend_kit._MODULE_EXPORTS
    )


def test_star_import_has_exact_historical_surface_and_identities() -> None:
    _run_fresh_process(
        """
import importlib
import inator_backend_kit

namespace = {}
exec("from inator_backend_kit import *", namespace)
assert set(namespace) - {"__builtins__"} == set(inator_backend_kit.__all__)
for export_name in inator_backend_kit.__all__:
    module_name, attribute_name = inator_backend_kit._EXPORTS[export_name]
    assert namespace[export_name] is getattr(
        importlib.import_module(f"inator_backend_kit.{module_name}"),
        attribute_name,
    )
"""
    )


def test_hasattr_getattr_pickle_and_annotation_compatibility() -> None:
    _run_fresh_process(
        """
import importlib
import pickle
from typing import get_type_hints

import inator_backend_kit

assert "EngineConfig" not in inator_backend_kit.__dict__
assert hasattr(inator_backend_kit, "EngineConfig")
engine_config = getattr(inator_backend_kit, "EngineConfig")
assert inator_backend_kit.__dict__["EngineConfig"] is engine_config
assert engine_config is importlib.import_module(
    "inator_backend_kit.database"
).EngineConfig
assert inator_backend_kit.database is importlib.import_module(
    "inator_backend_kit.database"
)
assert not hasattr(inator_backend_kit, "not_an_export")

assert "models" not in inator_backend_kit.__dict__
auth_user_mixin = getattr(inator_backend_kit, "AuthUserMixin")
models_module = importlib.import_module("inator_backend_kit.models")
assert auth_user_mixin is models_module.AuthUserMixin
assert inator_backend_kit.models is models_module

assert "audit" not in inator_backend_kit.__dict__
assert hasattr(inator_backend_kit, "audit")
assert inator_backend_kit.audit is importlib.import_module("inator_backend_kit.audit")

for export_name in (
    "AuthUserMixin",
    "EngineConfig",
    "AuditRowContext",
    "InvalidTimezoneError",
    "create_auth_router",
    "parse_invite_expires_in",
):
    value = getattr(inator_backend_kit, export_name)
    assert pickle.loads(pickle.dumps(value)) is value, export_name

from inator_backend_kit import AuditRowContext, EngineConfig

def consumer(
    config: EngineConfig,
    context: AuditRowContext,
) -> EngineConfig:
    return config

hints = get_type_hints(consumer)
assert hints == {
    "config": EngineConfig,
    "context": AuditRowContext,
    "return": EngineConfig,
}
"""
    )


@pytest.mark.parametrize("resolution_order", ("forward", "reverse", "interleaved"))
def test_every_public_export_and_submodule_resolves_in_fresh_process(
    resolution_order: str,
) -> None:
    _run_fresh_process(
        f"""
import importlib
import inator_backend_kit
from itertools import zip_longest

exports = list(inator_backend_kit.__all__)
modules = list(inator_backend_kit._MODULE_EXPORTS)

def check_module(module_name):
    package_module = getattr(inator_backend_kit, module_name)
    direct_module = importlib.import_module(f"inator_backend_kit.{{module_name}}")
    assert package_module is direct_module, module_name

def check_export(export_name):
    module_name, attribute_name = inator_backend_kit._EXPORTS[export_name]
    package_value = getattr(inator_backend_kit, export_name)
    direct_value = getattr(
        importlib.import_module(f"inator_backend_kit.{{module_name}}"),
        attribute_name,
    )
    assert package_value is direct_value, export_name
    assert inator_backend_kit.__dict__[export_name] is direct_value

if {resolution_order!r} == "forward":
    for export_name in exports:
        check_export(export_name)
    for module_name in modules:
        check_module(module_name)
elif {resolution_order!r} == "reverse":
    for module_name in reversed(modules):
        check_module(module_name)
    for export_name in reversed(exports):
        check_export(export_name)
else:
    for export_name, module_name in zip_longest(exports, modules):
        if export_name is not None:
            check_export(export_name)
        if module_name is not None:
            check_module(module_name)

assert set(inator_backend_kit.__all__).issubset(dir(inator_backend_kit))
assert set(inator_backend_kit._MODULE_EXPORTS).issubset(dir(inator_backend_kit))
"""
    )


def test_unknown_package_attribute_still_raises_attribute_error() -> None:
    import inator_backend_kit

    with pytest.raises(
        AttributeError,
        match="module 'inator_backend_kit' has no attribute 'not_an_export'",
    ):
        inator_backend_kit.not_an_export


# Modules that need the ``photos`` extra (Pillow) by design.
PHOTOS_EXTRA_MODULES = frozenset(
    {
        "inator_backend_kit.photos",
        "inator_backend_kit.avatars",
        "inator_backend_kit.workspace_avatars",
    }
)


def test_every_module_outside_the_photos_extra_imports_without_pillow() -> None:
    """An application without the ``photos`` extra still starts: the admin
    module once imported ``avatars`` at module level, so ``create_auth_bundle``
    raised ``ModuleNotFoundError: PIL`` (healthinator on 2.9.0)."""

    source = f"""
import importlib
import pkgutil
import sys

sys.modules["PIL"] = None
import inator_backend_kit

skip = {sorted(PHOTOS_EXTRA_MODULES)!r}
failed = []
for info in pkgutil.walk_packages(inator_backend_kit.__path__, "inator_backend_kit."):
    if info.name in skip:
        continue
    try:
        importlib.import_module(info.name)
    except ModuleNotFoundError as exc:
        if exc.name == "PIL" or (exc.name or "").startswith("PIL."):
            failed.append(info.name)
assert failed == [], failed
from inator_backend_kit import create_auth_bundle, setup_inator_app
"""
    _run_fresh_process(source, timeout_seconds=60)
