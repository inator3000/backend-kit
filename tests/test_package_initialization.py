from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest


PACKAGE_ROOT = Path(__file__).parents[1]
PUBLIC_EXPORTS_SHA256 = (
    "b25a6e8616d8194022624ce97fce54f5d7550e38387141227686cc73285a0cf4"
)
PUBLIC_EXPORT_MAP_SHA256 = (
    "49557de37ab2e672ac9eb2915e92199fb08237221f7084781306777779595ec9"
)
PURE_MODULE_EXPORTS = {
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
        "EngineConfig",
        "create_async_session_bundle",
    ),
    "database_errors": ("is_unique_violation",),
    "database_observability": (
        "PoolPressureConfig",
        "PoolPressureMonitor",
        "install_pool_pressure_logging",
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
}

PURE_MODULE_DEPENDENCIES = {
    "models": ("ids",),
    "application_models": ("api_models", "ids", "validation"),
    "context": ("ids",),
    "database": ("database_observability",),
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


@pytest.mark.parametrize("module_name", tuple(PURE_MODULE_EXPORTS))
def test_direct_pure_module_import_does_not_load_transport(
    module_name: str,
) -> None:
    expected_modules = ["inator_backend_kit", f"inator_backend_kit.{module_name}"]
    expected_modules.extend(
        f"inator_backend_kit.{dependency}"
        for dependency in PURE_MODULE_DEPENDENCIES.get(module_name, ())
    )

    _run_fresh_process(
        f"""
import importlib
import sys

importlib.import_module("inator_backend_kit.{module_name}")
kit_modules = sorted(
    name for name in sys.modules if name.startswith("inator_backend_kit")
)
assert kit_modules == {sorted(expected_modules)!r}, kit_modules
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
kit_modules = sorted(
    name for name in sys.modules if name.startswith("inator_backend_kit")
)
assert kit_modules == {
            sorted(
                set(
                    ["inator_backend_kit"]
                    + [f"inator_backend_kit.{name}" for name in PURE_MODULE_EXPORTS]
                    + [
                        f"inator_backend_kit.{dependency}"
                        for dependencies in PURE_MODULE_DEPENDENCIES.values()
                        for dependency in dependencies
                    ]
                )
            )!r
        }, kit_modules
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
        "message": "Cursor payload is not valid JSON",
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


def test_public_export_surface_and_defining_modules_are_frozen() -> None:
    import inator_backend_kit

    exports_payload = json.dumps(
        inator_backend_kit.__all__,
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode()
    export_map_payload = json.dumps(
        inator_backend_kit._EXPORTS,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode()

    assert len(inator_backend_kit.__all__) == 234
    assert len(set(inator_backend_kit.__all__)) == 234
    assert set(inator_backend_kit.__all__) == set(inator_backend_kit._EXPORTS)
    assert set(inator_backend_kit._EXPORTS).isdisjoint(
        inator_backend_kit._MODULE_EXPORTS
    )
    assert hashlib.sha256(exports_payload).hexdigest() == PUBLIC_EXPORTS_SHA256
    assert hashlib.sha256(export_map_payload).hexdigest() == PUBLIC_EXPORT_MAP_SHA256


def test_type_checking_exports_match_the_lazy_runtime_map_exactly() -> None:
    import inator_backend_kit

    source_path = PACKAGE_ROOT / "src/inator_backend_kit/__init__.py"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    type_checking_blocks = [
        node
        for node in tree.body
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.Name)
        and node.test.id == "TYPE_CHECKING"
    ]
    assert len(type_checking_blocks) == 1

    static_exports: dict[str, tuple[str, str]] = {}
    for statement in type_checking_blocks[0].body:
        assert isinstance(statement, ast.ImportFrom)
        assert statement.level == 1
        assert statement.module is not None
        for alias in statement.names:
            export_name = alias.asname or alias.name
            assert export_name not in static_exports
            static_exports[export_name] = (statement.module, alias.name)

    assert static_exports == inator_backend_kit._EXPORTS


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
