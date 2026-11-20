"""Reusable static checks for application/transport architecture boundaries.

The helpers in this module are deliberately static and dependency-free.  They
are intended for tests and release gates: an application chooses its own
module prefixes and allowlists to enforce independently documented dependency
and ownership rules without freezing private source structure.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath

_ROUTE_METHODS = frozenset(
    {
        "api_route",
        "delete",
        "get",
        "head",
        "options",
        "patch",
        "post",
        "put",
        "route",
        "trace",
        "websocket",
        "websocket_route",
    }
)
_ROUTE_MUTATION_METHODS = frozenset(
    {
        "add_api_route",
        "add_api_websocket_route",
        "add_route",
        "add_websocket_route",
        "include_router",
        "mount",
    }
)
_ROUTE_REFLECTION_NAMES = frozenset(
    {
        "APIRoute",
        "APIRouter",
        "FastAPI",
        "Route",
        "Router",
        "Starlette",
        "routes",
        *_ROUTE_METHODS,
        *_ROUTE_MUTATION_METHODS,
    }
)
_REFLECTIVE_IMPORT_ROOTS = frozenset({"builtins", "importlib"})
_FASTAPI_APP_TARGETS = frozenset({"fastapi.FastAPI", "fastapi.applications.FastAPI"})
_FASTAPI_ROUTE_TARGETS = frozenset({"fastapi.APIRoute", "fastapi.routing.APIRoute"})
_FASTAPI_ROUTER_TARGETS = frozenset({"fastapi.APIRouter", "fastapi.routing.APIRouter"})
_STARLETTE_APP_TARGETS = frozenset(
    {"starlette.Starlette", "starlette.applications.Starlette"}
)
_FASTAPI_APP_PROTOCOL = "fastapi-app"
_FASTAPI_ROUTE_PROTOCOL = "fastapi-route"
_FASTAPI_ROUTER_PROTOCOL = "fastapi-router"
_FASTAPI_APP_INSTANCE_PROTOCOL = "fastapi-app-instance"
_FASTAPI_ROUTE_INSTANCE_PROTOCOL = "fastapi-route-instance"
_FASTAPI_ROUTER_INSTANCE_PROTOCOL = "fastapi-router-instance"
_NON_HTTP_ROUTER_PROTOCOL = "non-http-router"
_AMBIGUOUS_HTTP_APP_PROTOCOL = "ambiguous-http-app"
_AMBIGUOUS_HTTP_ROUTE_PROTOCOL = "ambiguous-http-route"
_AMBIGUOUS_HTTP_ROUTER_PROTOCOL = "ambiguous-http-router"
_AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL = "ambiguous-http-app-instance"
_AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL = "ambiguous-http-route-instance"
_AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL = "ambiguous-http-router-instance"
_HTTP_APP_PROTOCOLS = frozenset({_FASTAPI_APP_PROTOCOL, _AMBIGUOUS_HTTP_APP_PROTOCOL})
_HTTP_ROUTE_PROTOCOLS = frozenset(
    {_FASTAPI_ROUTE_PROTOCOL, _AMBIGUOUS_HTTP_ROUTE_PROTOCOL}
)
_HTTP_ROUTER_PROTOCOLS = frozenset(
    {_FASTAPI_ROUTER_PROTOCOL, _AMBIGUOUS_HTTP_ROUTER_PROTOCOL}
)
_HTTP_APP_INSTANCE_PROTOCOLS = frozenset(
    {_FASTAPI_APP_INSTANCE_PROTOCOL, _AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL}
)
_HTTP_ROUTE_INSTANCE_PROTOCOLS = frozenset(
    {_FASTAPI_ROUTE_INSTANCE_PROTOCOL, _AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL}
)
_HTTP_ROUTER_INSTANCE_PROTOCOLS = frozenset(
    {_FASTAPI_ROUTER_INSTANCE_PROTOCOL, _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL}
)
_HTTP_APP_REFERENCE_PROTOCOLS = _HTTP_APP_PROTOCOLS | _HTTP_APP_INSTANCE_PROTOCOLS
_HTTP_ROUTE_REFERENCE_PROTOCOLS = _HTTP_ROUTE_PROTOCOLS | _HTTP_ROUTE_INSTANCE_PROTOCOLS
_HTTP_ROUTER_REFERENCE_PROTOCOLS = (
    _HTTP_ROUTER_PROTOCOLS | _HTTP_ROUTER_INSTANCE_PROTOCOLS
)
_HTTP_LINEAGE_MAX_PASSES = 32
_HTTP_SCAN_MAX_MODULES = 2048
_HTTP_SCAN_MAX_AST_NODES = 250_000
_HTTP_SCAN_MAX_PROTOCOL_BINDINGS = 50_000
_HTTP_SCAN_MAX_LINEAGE_WORK = 2_000_000
_HTTP_DIRECT_APP_OWNER_CALLS = frozenset(
    {
        "install_application_error_handler",
        "install_error_handlers",
        "install_netrun_application_error_handler",
        "install_request_body_admission",
        "setup_inator_app",
    }
)


@dataclass(frozen=True, slots=True, order=True)
class ArchitectureViolation:
    """One stable, source-addressable architecture failure."""

    path: str
    line: int
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.rule}: {self.message}"


@dataclass(frozen=True, slots=True, order=True)
class TransactionBoundary:
    """One exact, direct transaction-method call in source code.

    ``column`` is the zero-based UTF-8 byte offset reported by :mod:`ast`.
    ``receiver`` is the lexical terminal receiver name.  Zero-argument
    ``super()`` uses ``"super"``.
    """

    path: str
    line: int
    column: int
    caller: str
    receiver: str | None = field(compare=False)
    method: str = field(compare=False)
    _sort_tail: tuple[bool, str, str] = field(
        init=False,
        repr=False,
        compare=True,
    )

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "_sort_tail",
            (
                self.receiver is not None,
                self.receiver or "",
                self.method,
            ),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportBoundaryPolicy:
    """Import allow/deny policy for a package subtree.

    ``forbidden_prefixes`` always win.  When
    ``allowed_application_prefixes`` is non-empty, imports rooted in the same
    top-level package as ``package`` must match one of those prefixes.
    Standard-library and third-party imports remain allowed unless explicitly
    forbidden.
    """

    package: str
    forbidden_prefixes: tuple[str, ...] = ("fastapi", "starlette")
    allowed_application_prefixes: tuple[str, ...] = ()
    reject_dynamic_imports: bool = True
    reject_reflective_imports: bool = True
    reject_wildcard_imports: bool = True

    def __post_init__(self) -> None:
        _validate_module_prefix(self.package, field_name="package")
        for prefix in (*self.forbidden_prefixes, *self.allowed_application_prefixes):
            _validate_module_prefix(prefix, field_name="module prefix")


@dataclass(frozen=True, slots=True, kw_only=True)
class ImportCyclePolicy:
    """Internal import-graph scope for deterministic cycle detection."""

    package: str
    include_prefixes: tuple[str, ...] = ()
    ignore_prefixes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _validate_module_prefix(self.package, field_name="package")
        for prefix in (*self.include_prefixes, *self.ignore_prefixes):
            _validate_module_prefix(prefix, field_name="module prefix")


@dataclass(frozen=True, slots=True, kw_only=True)
class RouteAdapterPolicy:
    """Rules for thin HTTP route modules.

    The default accepts dependency/type imports but requires every function in
    the scanned files to be a route endpoint consisting of one returned,
    awaited application call.  Applications should set ``delegate_prefixes``
    to their application command/query packages.
    """

    package: str
    delegate_prefixes: tuple[str, ...]
    router_names: tuple[str, ...] = ("router",)
    forbidden_import_prefixes: tuple[str, ...] = ("db", "sqlalchemy")
    allowed_import_prefixes: tuple[str, ...] = ("sqlalchemy.ext.asyncio",)
    forbidden_session_methods: tuple[str, ...] = (
        "add",
        "add_all",
        "begin",
        "commit",
        "delete",
        "execute",
        "flush",
        "merge",
        "refresh",
        "rollback",
        "scalar",
        "scalars",
    )
    forbidden_sql_functions: tuple[str, ...] = (
        "delete",
        "insert",
        "select",
        "text",
        "update",
    )
    allow_non_route_functions: bool = False
    allow_classes: bool = False
    require_single_awaited_call: bool = True
    reject_dynamic_imports: bool = True
    reject_wildcard_imports: bool = True

    def __post_init__(self) -> None:
        _validate_module_prefix(self.package, field_name="package")
        if not self.delegate_prefixes:
            raise ValueError("delegate_prefixes must not be empty")
        for prefix in (
            *self.delegate_prefixes,
            *self.forbidden_import_prefixes,
            *self.allowed_import_prefixes,
        ):
            _validate_module_prefix(prefix, field_name="module prefix")
        if not self.router_names or any(
            not name.isidentifier() for name in self.router_names
        ):
            raise ValueError("router_names must contain Python identifiers")


@dataclass(frozen=True, slots=True, order=True)
class HttpEndpointDefinition:
    """One statically declared HTTP endpoint in a diagnostic inventory."""

    path: str
    line: int
    column: int
    router: str = field(compare=False)
    method: str = field(compare=False)
    endpoint: str = field(compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class HttpCompositionPolicy:
    """Canonical FastAPI source layout owned by one application.

    Paths are POSIX-style and relative to the supplied application package
    root. ``expected_http_modules`` and ``expected_endpoint_modules`` are
    compatibility options for an independently documented fixed layout, not a
    recommendation to mirror the current private file tree in a test. Router
    objects proven to originate under ``non_http_router_prefixes`` are excluded
    from HTTP-only naming rules; unresolved router-like objects remain
    violations.
    """

    package: str
    main_module: str = "main.py"
    transport_directory: str = "transport"
    dependencies_module: str = "transport/dependencies.py"
    http_directory: str = "transport/http"
    aggregator_module: str = "transport/http/router.py"
    app_name: str = "app"
    aggregator_export: str = "router"
    expected_http_modules: tuple[str, ...] | None = None
    expected_endpoint_modules: tuple[str, ...] | None = None
    non_http_router_prefixes: tuple[str, ...] = ("aiogram",)
    reject_dynamic_imports: bool = True
    reject_reflective_route_wiring: bool = True
    reject_legacy_route_modules: bool = True
    reject_dependency_facades: bool = True

    def __post_init__(self) -> None:
        _validate_module_prefix(self.package, field_name="package")
        if not self.app_name.isidentifier():
            raise ValueError("app_name must be a Python identifier")
        if not self.aggregator_export.isidentifier():
            raise ValueError("aggregator_export must be a Python identifier")
        _validate_relative_python_path(self.main_module, field_name="main_module")
        _validate_relative_directory(
            self.transport_directory,
            field_name="transport_directory",
        )
        _validate_relative_python_path(
            self.dependencies_module,
            field_name="dependencies_module",
        )
        _validate_relative_directory(
            self.http_directory,
            field_name="http_directory",
        )
        _validate_relative_python_path(
            self.aggregator_module,
            field_name="aggregator_module",
        )
        http_prefix = f"{self.http_directory.rstrip('/')}/"
        if not self.aggregator_module.startswith(http_prefix):
            raise ValueError("aggregator_module must be inside http_directory")
        if not self.dependencies_module.startswith(
            f"{self.transport_directory.rstrip('/')}/"
        ):
            raise ValueError("dependencies_module must be inside transport_directory")
        for field_name, inventory in (
            ("expected_http_modules", self.expected_http_modules),
            ("expected_endpoint_modules", self.expected_endpoint_modules),
        ):
            if inventory is None:
                continue
            if len(set(inventory)) != len(inventory):
                raise ValueError(f"{field_name} must not contain duplicates")
            for relative_path in inventory:
                _validate_relative_python_path(
                    relative_path,
                    field_name=field_name,
                )
        for prefix in self.non_http_router_prefixes:
            _validate_module_prefix(prefix, field_name="non_http_router_prefixes")


def _validate_module_prefix(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty module name")
    if any(not part.isidentifier() for part in value.split(".")):
        raise ValueError(f"{field_name} must be a dotted Python module name")


def _validate_relative_directory(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a relative directory path")
    path = PurePath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError(f"{field_name} must be a relative directory path")


def _validate_relative_python_path(value: str, *, field_name: str) -> None:
    _validate_relative_directory(value, field_name=field_name)
    if PurePath(value).suffix != ".py":
        raise ValueError(f"{field_name} must name a Python source file")


def _matches_prefix(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(f"{prefix}.")


def _iter_python_files(root: Path) -> tuple[Path, ...]:
    if not isinstance(root, Path):
        root = Path(root)
    if root.is_file():
        return (root,) if root.suffix == ".py" else ()
    return tuple(sorted(path for path in root.rglob("*.py") if path.is_file()))


def _python_files_to_check(root: Path, *, rule: str) -> tuple[Path, ...]:
    """The files a rule reads, or ``ValueError`` when there are none.

    A rule pointed at a directory that was renamed, mistyped or emptied would
    otherwise find nothing to object to and pass while checking nothing.
    """

    if not isinstance(root, Path):
        root = Path(root)
    if not root.is_dir() and not (root.is_file() and root.suffix == ".py"):
        raise ValueError(
            f"{rule} root {str(root)!r} is neither a directory nor a Python file"
        )
    files = _iter_python_files(root)
    if not files:
        raise ValueError(f"{rule} root {str(root)!r} holds no Python file")
    return files


def _module_name(path: Path, *, root: Path, package: str) -> tuple[str, bool]:
    relative = path.relative_to(root) if root.is_dir() else Path(path.name)
    parts = list(relative.with_suffix("").parts)
    is_package = bool(parts and parts[-1] == "__init__")
    if is_package:
        parts.pop()
    return ".".join((package, *parts)), is_package


def _resolve_import_from(
    node: ast.ImportFrom,
    *,
    current_module: str,
    current_is_package: bool,
) -> str | None:
    if node.level == 0:
        return node.module
    package_parts = current_module.split(".")
    if not current_is_package:
        package_parts.pop()
    parent_count = node.level - 1
    if parent_count > len(package_parts):
        return None
    resolved = package_parts[: len(package_parts) - parent_count]
    if node.module:
        resolved.extend(node.module.split("."))
    return ".".join(resolved)


def _constant_string(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_string(node.left, constants)
        right = _constant_string(node.right, constants)
        if left is not None and right is not None:
            return left + right
    return None


def _resolved_expression(
    node: ast.AST,
    bindings: dict[str, str | None],
    constants: dict[str, str],
) -> str | None:
    if isinstance(node, ast.Name):
        return bindings.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        owner = _resolved_expression(node.value, bindings, constants)
        return f"{owner}.{node.attr}" if owner else None
    if isinstance(node, ast.Subscript):
        owner = _resolved_expression(node.value, bindings, constants)
        attribute = _constant_string(node.slice, constants)
        if owner == "builtins" and attribute:
            return f"{owner}.{attribute}"
    if isinstance(node, ast.Call):
        target = _resolved_expression(node.func, bindings, constants)
        if target == "builtins.getattr" and len(node.args) >= 2:
            owner = _resolved_expression(node.args[0], bindings, constants)
            attribute = _constant_string(node.args[1], constants)
            if owner and attribute:
                return f"{owner}.{attribute}"
    return None


def _module_bindings(
    tree: ast.Module,
    *,
    current_module: str,
    current_is_package: bool,
) -> tuple[dict[str, str | None], dict[str, str]]:
    bindings: dict[str, str | None] = {
        "__builtins__": "builtins",
        "__import__": "builtins.__import__",
        "eval": "builtins.eval",
        "exec": "builtins.exec",
        "getattr": "builtins.getattr",
    }
    constants: dict[str, str] = {}

    for statement in tree.body:
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                bound = alias.asname or alias.name.split(".", maxsplit=1)[0]
                bindings[bound] = alias.name if alias.asname else bound
        elif isinstance(statement, ast.ImportFrom):
            module = _resolve_import_from(
                statement,
                current_module=current_module,
                current_is_package=current_is_package,
            )
            if module is not None:
                for alias in statement.names:
                    if alias.name != "*":
                        bindings[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            value = statement.value
            targets = (
                statement.targets
                if isinstance(statement, ast.Assign)
                else (statement.target,)
            )
            constant = _constant_string(value, constants) if value is not None else None
            resolved = (
                _resolved_expression(value, bindings, constants)
                if value is not None
                else None
            )
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings[target.id] = resolved
                    if constant is None:
                        constants.pop(target.id, None)
                    else:
                        constants[target.id] = constant
        elif isinstance(
            statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            bindings[statement.name] = None
    return bindings, constants


def _static_imports(
    tree: ast.AST,
    *,
    current_module: str,
    current_is_package: bool,
) -> Iterable[tuple[ast.AST, str]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = _resolve_import_from(
                node,
                current_module=current_module,
                current_is_package=current_is_package,
            )
            if module is None:
                yield node, "<unresolved-relative-import>"
                continue
            yield node, module
            for alias in node.names:
                if alias.name != "*":
                    yield node, f"{module}.{alias.name}"


def _dynamic_import_violations(
    tree: ast.Module,
    *,
    path: str,
    current_module: str,
    current_is_package: bool,
    reject_reflective_imports: bool,
) -> list[ArchitectureViolation]:
    bindings, constants = _module_bindings(
        tree,
        current_module=current_module,
        current_is_package=current_is_package,
    )
    assignments = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
    ]
    for _iteration in range(len(assignments) + 1):
        changed = False
        for assignment in assignments:
            targets = (
                assignment.targets
                if isinstance(assignment, ast.Assign)
                else (assignment.target,)
            )
            constant = _constant_string(assignment.value, constants)
            resolved = _resolved_expression(assignment.value, bindings, constants)
            for target_node in targets:
                if not isinstance(target_node, ast.Name):
                    continue
                if constant is not None and constants.get(target_node.id) != constant:
                    constants[target_node.id] = constant
                    changed = True
                if resolved is not None and bindings.get(target_node.id) != resolved:
                    bindings[target_node.id] = resolved
                    changed = True
        if not changed:
            break

    # Reserved dynamic-code entry points are rejected syntactically as well as
    # through the resolved binding graph.  This is intentionally fail-closed:
    # a local ``__import__ = harmless`` shadow must not be able to suppress a
    # real ``__import__`` call in another lexical scope merely because the
    # lightweight static resolver does not model every Python scope.
    reserved_aliases: dict[str, str] = {
        "__import__": "builtins.__import__",
        "eval": "builtins.eval",
        "exec": "builtins.exec",
    }
    for _iteration in range(len(assignments) + 1):
        changed = False
        for assignment in assignments:
            targets = (
                assignment.targets
                if isinstance(assignment, ast.Assign)
                else (assignment.target,)
            )
            source: str | None = None
            if isinstance(assignment.value, ast.Name):
                source = reserved_aliases.get(assignment.value.id)
            if source is None:
                resolved = _resolved_expression(assignment.value, bindings, constants)
                if resolved in {
                    "builtins.__import__",
                    "builtins.eval",
                    "builtins.exec",
                }:
                    source = resolved
            if source is None:
                continue
            for target_node in targets:
                if (
                    isinstance(target_node, ast.Name)
                    and reserved_aliases.get(target_node.id) != source
                ):
                    reserved_aliases[target_node.id] = source
                    changed = True
        if not changed:
            break
    violations: list[ArchitectureViolation] = []
    if reject_reflective_imports:
        for node, module in _static_imports(
            tree,
            current_module=current_module,
            current_is_package=current_is_package,
        ):
            if module.split(".", maxsplit=1)[0] in _REFLECTIVE_IMPORT_ROOTS:
                violations.append(
                    ArchitectureViolation(
                        path,
                        getattr(node, "lineno", 1),
                        "reflective-import",
                        f"imports reflective module {module!r}",
                    )
                )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = (
            reserved_aliases.get(node.func.id)
            if isinstance(node.func, ast.Name)
            else None
        )
        if target is None:
            target = _resolved_expression(node.func, bindings, constants)
        if target in {"builtins.eval", "builtins.exec"}:
            violations.append(
                ArchitectureViolation(
                    path,
                    node.lineno,
                    "dynamic-code",
                    f"calls {target.rsplit('.', maxsplit=1)[-1]}()",
                )
            )
        elif target in {"builtins.__import__", "importlib.import_module"}:
            module = _constant_string(node.args[0], constants) if node.args else None
            violations.append(
                ArchitectureViolation(
                    path,
                    node.lineno,
                    "dynamic-import",
                    f"loads {module!r}"
                    if module is not None
                    else "loads an unresolved module",
                )
            )
    return violations


def _wildcard_import_violations(
    tree: ast.Module,
    *,
    path: str,
    current_module: str,
    current_is_package: bool,
) -> list[ArchitectureViolation]:
    violations: list[ArchitectureViolation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not any(
            alias.name == "*" for alias in node.names
        ):
            continue
        module = _resolve_import_from(
            node,
            current_module=current_module,
            current_is_package=current_is_package,
        )
        violations.append(
            ArchitectureViolation(
                path,
                node.lineno,
                "wildcard-import",
                f"imports all names from {module or '<unresolved>'!r}",
            )
        )
    return violations


def _parse_file(
    path: Path, *, display_path: str
) -> tuple[ast.Module | None, list[ArchitectureViolation]]:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=display_path), []
    except (OSError, SyntaxError) as exc:
        return None, [
            ArchitectureViolation(
                display_path,
                getattr(exc, "lineno", 1) or 1,
                "source-parse",
                str(exc),
            )
        ]


def find_import_boundary_violations(
    root: str | Path,
    *,
    policy: ImportBoundaryPolicy,
) -> tuple[ArchitectureViolation, ...]:
    """Return deterministic violations for a pure application subtree."""

    root_path = Path(root)
    violations: list[ArchitectureViolation] = []
    app_root = policy.package.split(".", maxsplit=1)[0]
    for path in _python_files_to_check(root_path, rule="import boundary"):
        display_path = (
            path.name if root_path.is_file() else path.relative_to(root_path).as_posix()
        )
        current_module, current_is_package = _module_name(
            path,
            root=root_path,
            package=policy.package,
        )
        tree, parse_violations = _parse_file(path, display_path=display_path)
        violations.extend(parse_violations)
        if tree is None:
            continue
        if policy.reject_wildcard_imports:
            violations.extend(
                _wildcard_import_violations(
                    tree,
                    path=display_path,
                    current_module=current_module,
                    current_is_package=current_is_package,
                )
            )
        for node, module in _static_imports(
            tree,
            current_module=current_module,
            current_is_package=current_is_package,
        ):
            forbidden = module == "<unresolved-relative-import>" or any(
                _matches_prefix(module, prefix) for prefix in policy.forbidden_prefixes
            )
            if (
                not forbidden
                and policy.allowed_application_prefixes
                and module.split(".", maxsplit=1)[0] == app_root
                and not any(
                    _matches_prefix(module, prefix)
                    for prefix in policy.allowed_application_prefixes
                )
            ):
                forbidden = True
            if forbidden:
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        getattr(node, "lineno", 1),
                        "import-boundary",
                        f"imports forbidden module {module!r}",
                    )
                )
        if policy.reject_dynamic_imports:
            violations.extend(
                _dynamic_import_violations(
                    tree,
                    path=display_path,
                    current_module=current_module,
                    current_is_package=current_is_package,
                    reject_reflective_imports=policy.reject_reflective_imports,
                )
            )
    return tuple(sorted(set(violations)))


def _strongly_connected_components(
    graph: dict[str, set[str]],
) -> tuple[tuple[str, ...], ...]:
    """Return deterministic Tarjan SCCs for an internal module graph."""

    index = 0
    indexes: dict[str, int] = {}
    low_links: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[tuple[str, ...]] = []

    def visit(module: str) -> None:
        nonlocal index
        indexes[module] = index
        low_links[module] = index
        index += 1
        stack.append(module)
        on_stack.add(module)

        for target in sorted(graph[module]):
            if target not in indexes:
                visit(target)
                low_links[module] = min(low_links[module], low_links[target])
            elif target in on_stack:
                low_links[module] = min(low_links[module], indexes[target])

        if low_links[module] != indexes[module]:
            return
        component: list[str] = []
        while True:
            target = stack.pop()
            on_stack.remove(target)
            component.append(target)
            if target == module:
                break
        components.append(tuple(sorted(component)))

    for module in sorted(graph):
        if module not in indexes:
            visit(module)
    return tuple(sorted(components))


def find_import_cycle_violations(
    root: str | Path,
    *,
    policy: ImportCyclePolicy,
) -> tuple[ArchitectureViolation, ...]:
    """Find strongly connected components in an app-owned import graph.

    Only imports resolving to Python modules present below ``root`` create
    edges.  Symbol imports resolve to their longest known module prefix.  The
    policy can focus the graph on selected layers or ignore intentional
    composition/compatibility modules.
    """

    root_path = Path(root)
    if not root_path.is_dir():
        raise ValueError("import cycle root must be a directory")

    def in_scope(module: str) -> bool:
        if not _matches_prefix(module, policy.package):
            return False
        if policy.include_prefixes and not any(
            _matches_prefix(module, prefix) for prefix in policy.include_prefixes
        ):
            return False
        return not any(
            _matches_prefix(module, prefix) for prefix in policy.ignore_prefixes
        )

    module_paths: dict[str, Path] = {}
    module_is_package: dict[str, bool] = {}
    for path in _python_files_to_check(root_path, rule="import cycle"):
        module, is_package = _module_name(
            path,
            root=root_path,
            package=policy.package,
        )
        if in_scope(module):
            module_paths[module] = path
            module_is_package[module] = is_package

    known_modules = frozenset(module_paths)
    graph: dict[str, set[str]] = {module: set() for module in known_modules}
    violations: list[ArchitectureViolation] = []
    targets_by_specificity = tuple(
        sorted(known_modules, key=lambda module: (-len(module), module))
    )
    for module in sorted(known_modules):
        path = module_paths[module]
        display_path = path.relative_to(root_path).as_posix()
        tree, parse_violations = _parse_file(path, display_path=display_path)
        violations.extend(parse_violations)
        if tree is None:
            continue
        for _node, imported in _static_imports(
            tree,
            current_module=module,
            current_is_package=module_is_package[module],
        ):
            target = next(
                (
                    candidate
                    for candidate in targets_by_specificity
                    if _matches_prefix(imported, candidate)
                ),
                None,
            )
            if target is not None:
                graph[module].add(target)

    for component in _strongly_connected_components(graph):
        if len(component) == 1 and component[0] not in graph[component[0]]:
            continue
        display_path = module_paths[component[0]].relative_to(root_path).as_posix()
        violations.append(
            ArchitectureViolation(
                display_path,
                1,
                "import-cycle",
                "strongly connected internal imports: " + ", ".join(component),
            )
        )
    return tuple(sorted(set(violations)))


def _is_route_decorator(node: ast.expr, *, router_names: Sequence[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in router_names
        and node.func.attr in _ROUTE_METHODS
    )


def _call_target(call: ast.Call, bindings: dict[str, str | None]) -> str | None:
    constants: dict[str, str] = {}
    return _resolved_expression(call.func, bindings, constants)


def find_route_adapter_violations(
    root: str | Path,
    *,
    policy: RouteAdapterPolicy,
) -> tuple[ArchitectureViolation, ...]:
    """Return deterministic violations for HTTP route adapter modules."""

    root_path = Path(root)
    violations: list[ArchitectureViolation] = []
    for path in _python_files_to_check(root_path, rule="route adapter"):
        display_path = (
            path.name if root_path.is_file() else path.relative_to(root_path).as_posix()
        )
        current_module, current_is_package = _module_name(
            path,
            root=root_path,
            package=policy.package,
        )
        tree, parse_violations = _parse_file(path, display_path=display_path)
        violations.extend(parse_violations)
        if tree is None:
            continue
        bindings, constants = _module_bindings(
            tree,
            current_module=current_module,
            current_is_package=current_is_package,
        )

        if policy.reject_wildcard_imports:
            violations.extend(
                _wildcard_import_violations(
                    tree,
                    path=display_path,
                    current_module=current_module,
                    current_is_package=current_is_package,
                )
            )

        for node, module in _static_imports(
            tree,
            current_module=current_module,
            current_is_package=current_is_package,
        ):
            if any(
                _matches_prefix(module, prefix)
                for prefix in policy.allowed_import_prefixes
            ):
                continue
            if any(
                _matches_prefix(module, prefix)
                for prefix in policy.forbidden_import_prefixes
            ):
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        getattr(node, "lineno", 1),
                        "route-persistence-import",
                        f"imports persistence module {module!r}",
                    )
                )
        if policy.reject_dynamic_imports:
            violations.extend(
                _dynamic_import_violations(
                    tree,
                    path=display_path,
                    current_module=current_module,
                    current_is_package=current_is_package,
                    reject_reflective_imports=True,
                )
            )

        if not policy.allow_classes:
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    violations.append(
                        ArchitectureViolation(
                            display_path,
                            node.lineno,
                            "route-class",
                            f"defines class {node.name!r}",
                        )
                    )

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            is_route = any(
                _is_route_decorator(decorator, router_names=policy.router_names)
                for decorator in node.decorator_list
            )
            if not is_route:
                if not policy.allow_non_route_functions:
                    violations.append(
                        ArchitectureViolation(
                            display_path,
                            node.lineno,
                            "route-helper",
                            f"defines non-route function {node.name!r}",
                        )
                    )
                continue

            arguments = {
                argument.arg
                for argument in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                )
            }
            if node.args.vararg:
                arguments.add(node.args.vararg.arg)
            if node.args.kwarg:
                arguments.add(node.args.kwarg.arg)

            for call in (
                candidate
                for candidate in ast.walk(node)
                if isinstance(candidate, ast.Call)
            ):
                target = _call_target(call, bindings)
                receiver = (
                    target.rsplit(".", maxsplit=1)[0]
                    if target and "." in target
                    else None
                )
                method = target.rsplit(".", maxsplit=1)[-1] if target else None
                if method in policy.forbidden_session_methods and (
                    receiver is None
                    or receiver in arguments
                    or not any(
                        _matches_prefix(target, prefix)
                        for prefix in policy.delegate_prefixes
                    )
                ):
                    violations.append(
                        ArchitectureViolation(
                            display_path,
                            call.lineno,
                            "route-session-call",
                            f"calls forbidden persistence method {method!r}",
                        )
                    )
                if (
                    method in policy.forbidden_sql_functions
                    and target
                    and any(
                        _matches_prefix(target, prefix)
                        for prefix in ("sqlalchemy", "sqlalchemy.sql")
                    )
                ):
                    violations.append(
                        ArchitectureViolation(
                            display_path,
                            call.lineno,
                            "route-sql-call",
                            f"calls SQL constructor {target!r}",
                        )
                    )

            if not policy.require_single_awaited_call:
                continue
            body = list(node.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]
            body = _named_result_returned(body)
            if len(body) != 1 or not isinstance(body[0], ast.Return):
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        node.lineno,
                        "route-one-call",
                        f"route {node.name!r} must contain one return statement",
                    )
                )
                continue
            returned = body[0].value
            if not isinstance(returned, ast.Await) or not isinstance(
                returned.value, ast.Call
            ):
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        body[0].lineno,
                        "route-one-call",
                        f"route {node.name!r} must return one awaited application call",
                    )
                )
                continue
            target = _call_target(returned.value, bindings)
            root_name = (
                returned.value.func.value.id
                if isinstance(returned.value.func, ast.Attribute)
                and isinstance(returned.value.func.value, ast.Name)
                else None
            )
            if root_name in arguments:
                target = None
            if target is None or not any(
                _matches_prefix(target, prefix) for prefix in policy.delegate_prefixes
            ):
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        returned.value.lineno,
                        "route-delegate",
                        f"route {node.name!r} does not call an allowed application module",
                    )
                )
    return tuple(sorted(set(violations)))


def _named_result_returned(body: list[ast.stmt]) -> list[ast.stmt]:
    """``page = await call(...)`` then ``return page`` as the one return it is.

    The rule asks for one returned, awaited call; naming the result first
    changes no behaviour, so a rule that failed on it would fail a refactor.
    """

    if len(body) != 2 or not isinstance(body[1], ast.Return):
        return body
    assigned, returned = body
    if isinstance(assigned, ast.Assign) and len(assigned.targets) == 1:
        target, value = assigned.targets[0], assigned.value
    elif isinstance(assigned, ast.AnnAssign) and assigned.value is not None:
        target, value = assigned.target, assigned.value
    else:
        return body
    if not (
        isinstance(target, ast.Name)
        and isinstance(returned.value, ast.Name)
        and returned.value.id == target.id
    ):
        return body
    return [ast.Return(value=value, lineno=assigned.lineno, col_offset=assigned.col_offset)]


def find_http_endpoint_definitions(
    root: str | Path,
    *,
    policy: HttpCompositionPolicy,
) -> tuple[HttpEndpointDefinition, ...]:
    """Recursively inventory direct FastAPI endpoint decorators."""

    from ._architecture_http import find_http_endpoint_definitions as implementation

    return implementation(root, policy=policy)


def find_http_composition_violations(
    root: str | Path,
    *,
    policy: HttpCompositionPolicy,
) -> tuple[ArchitectureViolation, ...]:
    """Enforce one recursive, statically composed FastAPI HTTP namespace."""

    from ._architecture_http import (
        find_http_composition_violations as implementation,
    )

    return implementation(root, policy=policy)


def find_transaction_boundaries(
    root: str | Path,
    *,
    methods: Sequence[str] = ("begin", "commit", "rollback"),
    receiver_names: Sequence[str] | None = None,
) -> tuple[TransactionBoundary, ...]:
    """Inventory direct lexical transaction calls in deterministic order.

    The implementation lives in a private focused module; this wrapper keeps
    the original import path, signature, classes and behavior stable.
    """

    from ._architecture_transactions import (
        find_transaction_boundaries as implementation,
    )

    return implementation(
        root,
        methods=methods,
        receiver_names=receiver_names,
    )


def find_transaction_boundary_violations(
    root: str | Path,
    *,
    allowed_relative_globs: Sequence[str],
    allowed_function_globs: Sequence[str] = (),
    methods: Sequence[str] = ("begin", "commit", "rollback"),
    receiver_names: Sequence[str] | None = None,
) -> tuple[ArchitectureViolation, ...]:
    """Reject transactions outside declared module/function owners.

    Indirect and reflective access remains non-allowlistable.  The stable
    facade delegates to the focused lexical scanner implementation.
    """

    from ._architecture_transactions import (
        find_transaction_boundary_violations as implementation,
    )

    return implementation(
        root,
        allowed_relative_globs=allowed_relative_globs,
        allowed_function_globs=allowed_function_globs,
        methods=methods,
        receiver_names=receiver_names,
    )


def find_port_type_violations(
    package: str,
    *,
    check_parameters: bool = False,
) -> tuple[ArchitectureViolation, ...]:
    """Reject ``ports`` Protocols whose results do not name their type.

    Every public method and property of every Protocol defined under
    ``package`` must declare a return type, and neither that type nor a
    Protocol attribute may contain ``object``, ``Any`` or a container
    without parameters (``dict``, ``Mapping``, ``list``, ...), which is a
    container of ``Any``. A port that erases its result lets a wrong shape
    travel from infrastructure to the wire unseen by the type checker.
    ``check_parameters=True`` applies the same rule to parameters.

    Unlike the lexical checks this one imports ``package``, because aliases
    and forward references only say what they mean once evaluated. An
    annotation that cannot be resolved is reported, not raised.
    """

    from ._architecture_port_types import (
        find_port_type_violations as implementation,
    )

    return implementation(package, check_parameters=check_parameters)


def assert_no_architecture_violations(
    violations: Iterable[ArchitectureViolation],
) -> None:
    """Raise one readable assertion containing all deterministic violations."""

    found = tuple(sorted(set(violations)))
    if found:
        report = "\n".join(f"- {violation}" for violation in found)
        raise AssertionError(f"Architecture violations:\n{report}")


__all__ = [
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
    "find_port_type_violations",
    "find_route_adapter_violations",
    "find_transaction_boundaries",
    "find_transaction_boundary_violations",
]
