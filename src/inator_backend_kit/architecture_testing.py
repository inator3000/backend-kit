"""Reusable AST ratchets for application/transport architecture boundaries.

The helpers in this module are deliberately static and dependency-free.  They
are intended for tests and release gates: an application chooses its own
module prefixes and allowlists, then freezes the desired dependency direction.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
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
    """One statically declared HTTP endpoint in an application tree.

    The inventory is deliberately source-addressable and recursive.  A caller
    can freeze the complete tuple so that adding a sibling or nested feature
    endpoint requires an explicit architecture-review update.
    """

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
    root.  ``expected_http_modules`` and ``expected_endpoint_modules`` are
    optional exact recursive inventories relative to ``http_directory``.
    Applications should set both once migration is complete.  Router objects
    proven to originate under ``non_http_router_prefixes`` are excluded from
    HTTP-only naming rules; unresolved router-like objects remain violations.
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
    for path in _iter_python_files(root_path):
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
    for path in _iter_python_files(root_path):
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
    for path in _iter_python_files(root_path):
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


@dataclass(slots=True)
class _HttpSourceModule:
    path: Path
    relative_path: str
    module: str
    is_package: bool
    tree: ast.Module
    bindings: dict[str, str | None]
    constants: dict[str, str]
    router_names: set[str]
    protocol_bindings: dict[str, str]
    qualified_protocols: dict[str, str]
    non_http_router_prefixes: tuple[str, ...]
    shadowed_name_ids: set[int]
    nodes: tuple[ast.AST, ...]
    route_decorator_owner_names: set[str]
    candidate_owner_names: set[str]
    unresolved_binding_names: set[str]
    import_bindings: tuple[tuple[str, str], ...]
    class_definitions: tuple[ast.ClassDef, ...]
    assignments: tuple[ast.Assign | ast.AnnAssign | ast.NamedExpr, ...]
    final_top_level_assignments: dict[str, int]
    top_level_statement_ids: set[int]
    expression_protocol_nodes: dict[int, tuple[ast.AST, ...]]


def _relative_module_name(relative_path: str, *, package: str) -> str:
    parts = list(PurePath(relative_path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join((package, *parts))


def _is_relative_to_directory(relative_path: str, directory: str) -> bool:
    path_parts = PurePath(relative_path).parts
    directory_parts = PurePath(directory).parts
    return path_parts[: len(directory_parts)] == directory_parts


def _http_constant_string(
    node: ast.AST,
    constants: dict[str, str],
) -> str | None:
    resolved = _constant_string(node, constants)
    if resolved is not None:
        return resolved
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                return None
            parts.append(value.value)
        return "".join(parts)
    if (
        isinstance(node, ast.Call)
        and not node.keywords
        and len(node.args) == 1
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
    ):
        separator = _http_constant_string(node.func.value, constants)
        values = node.args[0]
        if separator is None or not isinstance(values, (ast.List, ast.Set, ast.Tuple)):
            return None
        parts = tuple(
            _http_constant_string(element, constants) for element in values.elts
        )
        if any(part is None for part in parts):
            return None
        return separator.join(part for part in parts if part is not None)
    return None


def _http_constants(
    tree: ast.Module,
    initial: dict[str, str],
    *,
    nodes: tuple[ast.AST, ...] | None = None,
) -> dict[str, str]:
    constants = dict(initial)
    assignments = tuple(
        node
        for node in (nodes if nodes is not None else ast.walk(tree))
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
    )
    for _iteration in range(len(assignments) + 1):
        changed = False
        for assignment in assignments:
            value = _http_constant_string(assignment.value, constants)
            if value is None:
                continue
            targets = (
                assignment.targets
                if isinstance(assignment, ast.Assign)
                else (assignment.target,)
            )
            for target in targets:
                if isinstance(target, ast.Name) and constants.get(target.id) != value:
                    constants[target.id] = value
                    changed = True
        if not changed:
            break
    return constants


def _http_expression_name(
    node: ast.AST,
    bindings: dict[str, str | None],
    constants: dict[str, str],
) -> str | None:
    if isinstance(node, ast.Name):
        return bindings.get(node.id) or node.id
    if isinstance(node, ast.Attribute):
        owner = _http_expression_name(node.value, bindings, constants)
        return f"{owner}.{node.attr}" if owner else None
    if isinstance(node, ast.Subscript):
        owner = _http_expression_name(node.value, bindings, constants)
        key = _http_constant_string(node.slice, constants)
        if owner and key:
            return f"{owner}.{key}"
        if (
            owner
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, int)
            and not isinstance(node.slice.value, bool)
        ):
            return f"{owner}[{node.slice.value}]"
    if isinstance(node, ast.Call):
        target = _http_expression_name(node.func, bindings, constants)
        if (
            target
            and target.rsplit(".", maxsplit=1)[-1]
            in {
                "getattr",
                "__getattribute__",
            }
            and len(node.args) >= 2
        ):
            owner = _http_expression_name(node.args[0], bindings, constants)
            attribute = _http_constant_string(node.args[1], constants)
            if owner and attribute:
                return f"{owner}.{attribute}"
        if (
            target
            and target.rsplit(".", maxsplit=1)[-1] == "vars"
            and len(node.args) == 1
            and not node.keywords
        ):
            return _http_expression_name(node.args[0], bindings, constants)
    return None


def _assignment_targets(
    statement: ast.Assign | ast.AnnAssign | ast.NamedExpr,
) -> tuple[ast.expr, ...]:
    if isinstance(statement, ast.Assign):
        return tuple(statement.targets)
    return (statement.target,)


def _simple_assignment_name(
    statement: ast.Assign | ast.AnnAssign,
) -> str | None:
    targets = _assignment_targets(statement)
    if len(targets) == 1 and isinstance(targets[0], ast.Name):
        return targets[0].id
    return None


def _http_protocol_for_target(
    target: str | None,
    *,
    module: _HttpSourceModule,
    qualified_protocols: dict[str, str] | None = None,
) -> str | None:
    if target is None:
        return None
    if target in _FASTAPI_ROUTER_TARGETS:
        return _FASTAPI_ROUTER_PROTOCOL
    if target in _FASTAPI_ROUTE_TARGETS:
        return _FASTAPI_ROUTE_PROTOCOL
    if target in _FASTAPI_APP_TARGETS:
        return _FASTAPI_APP_PROTOCOL
    if target in _STARLETTE_APP_TARGETS:
        return _AMBIGUOUS_HTTP_APP_PROTOCOL
    protocols = (
        module.qualified_protocols
        if qualified_protocols is None
        else qualified_protocols
    )
    if target in protocols:
        return protocols[target]
    if any(
        _matches_prefix(target, prefix) for prefix in module.non_http_router_prefixes
    ):
        return _NON_HTTP_ROUTER_PROTOCOL

    terminal = target.rsplit(".", maxsplit=1)[-1]
    root = target.split(".", maxsplit=1)[0]
    if terminal == "APIRouter" or (root == "starlette" and terminal == "Router"):
        return _AMBIGUOUS_HTTP_ROUTER_PROTOCOL
    if terminal == "APIRoute" or (
        root == "starlette" and terminal in {"Mount", "Route", "WebSocketRoute"}
    ):
        return _AMBIGUOUS_HTTP_ROUTE_PROTOCOL
    if terminal == "FastAPI":
        return _AMBIGUOUS_HTTP_APP_PROTOCOL
    return None


def _merge_http_protocol(current: str | None, candidate: str) -> str:
    if current is None or current == candidate:
        return candidate
    combined = {current, candidate}
    if combined.intersection(_HTTP_APP_REFERENCE_PROTOCOLS):
        if combined.intersection(_HTTP_APP_PROTOCOLS):
            return _AMBIGUOUS_HTTP_APP_PROTOCOL
        return _AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL
    if combined.intersection(_HTTP_ROUTE_REFERENCE_PROTOCOLS):
        if combined.intersection(_HTTP_ROUTE_PROTOCOLS):
            return _AMBIGUOUS_HTTP_ROUTE_PROTOCOL
        return _AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL
    if combined.intersection(_HTTP_ROUTER_PROTOCOLS):
        return _AMBIGUOUS_HTTP_ROUTER_PROTOCOL
    return _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL


def _http_instance_protocol(protocol: str) -> str:
    return {
        _FASTAPI_APP_PROTOCOL: _FASTAPI_APP_INSTANCE_PROTOCOL,
        _AMBIGUOUS_HTTP_APP_PROTOCOL: _AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL,
        _FASTAPI_ROUTE_PROTOCOL: _FASTAPI_ROUTE_INSTANCE_PROTOCOL,
        _AMBIGUOUS_HTTP_ROUTE_PROTOCOL: _AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL,
        _FASTAPI_ROUTER_PROTOCOL: _FASTAPI_ROUTER_INSTANCE_PROTOCOL,
        _AMBIGUOUS_HTTP_ROUTER_PROTOCOL: _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL,
    }.get(protocol, protocol)


def _ambiguous_http_protocol(protocol: str) -> str | None:
    if protocol in _HTTP_APP_PROTOCOLS:
        return _AMBIGUOUS_HTTP_APP_PROTOCOL
    if protocol in _HTTP_APP_INSTANCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL
    if protocol in _HTTP_ROUTE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTE_PROTOCOL
    if protocol in _HTTP_ROUTE_INSTANCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL
    if protocol in _HTTP_ROUTER_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTER_PROTOCOL
    if protocol in _HTTP_ROUTER_INSTANCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL
    return None


def _http_expression_protocol(
    node: ast.AST,
    *,
    module: _HttpSourceModule,
    qualified_protocols: dict[str, str] | None = None,
) -> str | None:
    if isinstance(node, ast.Name):
        if id(node) in module.shadowed_name_ids:
            shadowed_protocol = module.protocol_bindings.get(node.id)
            return (
                shadowed_protocol
                if shadowed_protocol == _NON_HTTP_ROUTER_PROTOCOL
                else None
            )
        protocol = module.protocol_bindings.get(node.id)
        if protocol is not None:
            return protocol
    target = _http_expression_name(node, module.bindings, module.constants)
    if target is not None and target in module.protocol_bindings:
        return module.protocol_bindings[target]
    if isinstance(node, ast.Subscript):
        owner = _http_expression_name(
            node.value,
            module.bindings,
            module.constants,
        )
        stored_protocols = (
            protocol
            for name, protocol in module.protocol_bindings.items()
            if owner is not None
            and (name.startswith(f"{owner}.") or name.startswith(f"{owner}["))
        )
        stored_protocol = None
        for protocol in stored_protocols:
            stored_protocol = _merge_http_protocol(stored_protocol, protocol)
        if stored_protocol is not None:
            return stored_protocol
        container_protocol = _http_expression_protocol(
            node.value,
            module=module,
            qualified_protocols=qualified_protocols,
        )
        if container_protocol is not None:
            return _ambiguous_http_protocol(container_protocol)
    return _http_protocol_for_target(
        target,
        module=module,
        qualified_protocols=qualified_protocols,
    )


def _non_http_router_names(module: _HttpSourceModule) -> set[str]:
    return {
        name
        for name, protocol in module.protocol_bindings.items()
        if protocol == _NON_HTTP_ROUTER_PROTOCOL
    }


def _http_router_candidate_names(module: _HttpSourceModule) -> set[str]:
    return {
        name
        for name, protocol in module.protocol_bindings.items()
        if protocol in _HTTP_ROUTER_REFERENCE_PROTOCOLS
    }


def _http_value_protocol(
    node: ast.AST,
    *,
    module: _HttpSourceModule,
    qualified_protocols: dict[str, str],
) -> str | None:
    target = node.func if isinstance(node, ast.Call) else node
    protocol = _http_expression_protocol(
        target,
        module=module,
        qualified_protocols=qualified_protocols,
    )
    referenced_protocol = None
    protocol_nodes = module.expression_protocol_nodes.get(id(node))
    if protocol_nodes is None:
        protocol_nodes = tuple(
            descendant
            for descendant in ast.walk(node)
            if descendant is not target
            and isinstance(descendant, (ast.Name, ast.Attribute, ast.Subscript))
        )
        module.expression_protocol_nodes[id(node)] = protocol_nodes
    for candidate in protocol_nodes:
        candidate_protocol = _http_expression_protocol(
            candidate,
            module=module,
            qualified_protocols=qualified_protocols,
        )
        if candidate_protocol is not None:
            referenced_protocol = _merge_http_protocol(
                referenced_protocol,
                candidate_protocol,
            )
    referenced_ambiguity = (
        _ambiguous_http_protocol(referenced_protocol)
        if referenced_protocol is not None
        else None
    )
    if isinstance(node, ast.Call):
        if protocol is not None and not (
            protocol == _NON_HTTP_ROUTER_PROTOCOL and referenced_ambiguity is not None
        ):
            return _http_instance_protocol(protocol)
        return referenced_ambiguity
    if protocol is not None:
        return protocol
    if referenced_protocol == _NON_HTTP_ROUTER_PROTOCOL:
        return _NON_HTTP_ROUTER_PROTOCOL
    return referenced_ambiguity


def _http_assignment_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Starred):
        return _http_assignment_names(node.value)
    if isinstance(node, (ast.List, ast.Tuple)):
        return {
            name for element in node.elts for name in _http_assignment_names(element)
        }
    return set()


def _http_shadowed_name_ids(
    tree: ast.Module,
    *,
    nodes: tuple[ast.AST, ...] | None = None,
) -> set[int]:
    source_nodes = nodes if nodes is not None else tuple(ast.walk(tree))
    parents = {
        id(child): parent
        for parent in source_nodes
        for child in ast.iter_child_nodes(parent)
    }
    scope_types = (
        ast.FunctionDef,
        ast.AsyncFunctionDef,
        ast.Lambda,
        ast.ClassDef,
        ast.ListComp,
        ast.SetComp,
        ast.GeneratorExp,
        ast.DictComp,
    )
    declarations: dict[
        int,
        tuple[frozenset[str], frozenset[str], frozenset[str]],
    ] = {}
    shadowed: set[int] = set()
    for name in (node for node in source_nodes if isinstance(node, ast.Name)):
        current = parents.get(id(name))
        while current is not None:
            if isinstance(current, scope_types):
                scope_declarations = declarations.get(id(current))
                if scope_declarations is None:
                    scope_declarations = _transaction_scope_declarations(current)
                    declarations[id(current)] = scope_declarations
                local_names, global_names, _nonlocal_names = scope_declarations
                if name.id in global_names:
                    break
                if name.id in local_names:
                    shadowed.add(id(name))
                    break
            current = parents.get(id(current))
    return shadowed


def _http_final_top_level_assignments(tree: ast.Module) -> dict[str, int]:
    final: dict[str, int] = {}
    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        for target in _assignment_targets(statement):
            for name in _http_assignment_names(target):
                final[name] = id(statement)
    return final


def _http_assignment_pairs(
    target: ast.AST,
    value: ast.AST,
) -> Iterable[tuple[ast.AST, ast.AST]]:
    if isinstance(target, ast.Starred):
        yield from _http_assignment_pairs(target.value, value)
        return
    if isinstance(target, (ast.List, ast.Tuple)) and isinstance(
        value,
        (ast.List, ast.Tuple),
    ):
        starred = tuple(
            index
            for index, target_element in enumerate(target.elts)
            if isinstance(target_element, ast.Starred)
        )
        if len(starred) == 1:
            star_index = starred[0]
            suffix_length = len(target.elts) - star_index - 1
            if len(value.elts) >= star_index + suffix_length:
                for index in range(star_index):
                    yield from _http_assignment_pairs(
                        target.elts[index],
                        value.elts[index],
                    )
                middle_end = len(value.elts) - suffix_length
                yield from _http_assignment_pairs(
                    target.elts[star_index],
                    ast.List(
                        elts=list(value.elts[star_index:middle_end]),
                        ctx=ast.Load(),
                    ),
                )
                for offset in range(1, suffix_length + 1):
                    yield from _http_assignment_pairs(
                        target.elts[-offset],
                        value.elts[-offset],
                    )
                return
        elif not starred and len(target.elts) == len(value.elts):
            for target_element, value_element in zip(
                target.elts,
                value.elts,
                strict=True,
            ):
                yield from _http_assignment_pairs(target_element, value_element)
            return
    if isinstance(target, (ast.Name, ast.Attribute, ast.Subscript)) and isinstance(
        value,
        (ast.List, ast.Tuple),
    ):
        for index, value_element in enumerate(value.elts):
            yield from _http_assignment_pairs(
                ast.Subscript(
                    value=target,
                    slice=ast.Constant(value=index),
                    ctx=ast.Store(),
                ),
                value_element,
            )
        return
    if isinstance(target, (ast.Name, ast.Attribute, ast.Subscript)) and isinstance(
        value,
        ast.Dict,
    ):
        stored = False
        for key, value_element in zip(value.keys, value.values, strict=True):
            if isinstance(key, ast.Constant) and (
                (isinstance(key.value, str) and bool(key.value))
                or (isinstance(key.value, int) and not isinstance(key.value, bool))
            ):
                stored = True
                yield from _http_assignment_pairs(
                    ast.Subscript(
                        value=target,
                        slice=key,
                        ctx=ast.Store(),
                    ),
                    value_element,
                )
            else:
                stored = True
                yield from _http_assignment_pairs(
                    ast.Attribute(
                        value=target,
                        attr="*",
                        ctx=ast.Store(),
                    ),
                    value_element,
                )
        if stored:
            return
    yield target, value


def _http_route_decorator_owner_names(
    tree: ast.Module,
    *,
    nodes: tuple[ast.AST, ...] | None = None,
) -> set[str]:
    source_nodes = nodes if nodes is not None else ast.walk(tree)
    names: set[str] = set()
    for definition in (
        node
        for node in source_nodes
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ):
        for _decorator, route_attribute in _route_method_decorators(definition):
            names.update(
                candidate.id
                for candidate in ast.walk(route_attribute.value)
                if isinstance(candidate, ast.Name)
            )
    return names


def _http_candidate_owner_names(
    tree: ast.Module,
    *,
    nodes: tuple[ast.AST, ...] | None = None,
) -> set[str]:
    source_nodes = nodes if nodes is not None else tuple(ast.walk(tree))
    names = {
        node.value.id
        for node in source_nodes
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.attr in _ROUTE_MUTATION_METHODS | {"routes"}
    }
    return names | _http_route_decorator_owner_names(tree, nodes=source_nodes)


def _http_unresolved_binding_names(
    tree: ast.Module,
    *,
    nodes: tuple[ast.AST, ...] | None = None,
) -> set[str]:
    names: set[str] = set()
    for node in nodes if nodes is not None else ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            names.update(
                argument.arg
                for argument in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                )
            )
            if node.args.vararg is not None:
                names.add(node.args.vararg.arg)
            if node.args.kwarg is not None:
                names.add(node.args.kwarg.arg)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            names.update(_http_assignment_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    names.update(_http_assignment_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
    return names


def _http_non_http_annotated_parameter_names(
    module: _HttpSourceModule,
    *,
    qualified_protocols: dict[str, str],
) -> set[str]:
    proven: dict[str, bool] = {}
    for node in module.nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            positional = (*node.args.posonlyargs, *node.args.args)
            for argument in (*positional, *node.args.kwonlyargs):
                is_non_http = bool(
                    argument.annotation is not None
                    and _http_expression_protocol(
                        argument.annotation,
                        module=module,
                        qualified_protocols=qualified_protocols,
                    )
                    == _NON_HTTP_ROUTER_PROTOCOL
                )
                proven[argument.arg] = proven.get(argument.arg, True) and is_non_http
            for argument in (node.args.vararg, node.args.kwarg):
                if argument is not None:
                    proven[argument.arg] = False
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            for name in _http_assignment_names(node.target):
                proven[name] = False
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    for name in _http_assignment_names(item.optional_vars):
                        proven[name] = False
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            proven[node.name] = False
    return {name for name, is_proven in proven.items() if is_proven}


def _http_import_bindings(
    module: _HttpSourceModule,
) -> Iterable[tuple[str, str]]:
    for node in module.nodes:
        if isinstance(node, ast.Import):
            for imported in node.names:
                name = imported.asname or imported.name.split(".", maxsplit=1)[0]
                target = imported.name if imported.asname else name
                yield name, target
        elif isinstance(node, ast.ImportFrom):
            imported_from = _resolve_import_from(
                node,
                current_module=module.module,
                current_is_package=module.is_package,
            )
            if imported_from is None:
                continue
            for imported in node.names:
                if imported.name == "*":
                    continue
                yield (
                    imported.asname or imported.name,
                    f"{imported_from}.{imported.name}",
                )


def _derived_http_protocol(protocol: str) -> str:
    if protocol in _HTTP_APP_REFERENCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_APP_PROTOCOL
    if protocol in _HTTP_ROUTE_REFERENCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTE_PROTOCOL
    if protocol in _HTTP_ROUTER_REFERENCE_PROTOCOLS:
        return _AMBIGUOUS_HTTP_ROUTER_PROTOCOL
    return protocol


def _populate_http_protocol_lineage(
    modules: dict[str, _HttpSourceModule],
) -> bool:
    taint_unresolved_imports = False
    base_work = sum(len(module.nodes) for module in modules.values())
    lineage_work = 0
    for _pass in range(_HTTP_LINEAGE_MAX_PASSES):
        lineage_work += base_work
        if lineage_work > _HTTP_SCAN_MAX_LINEAGE_WORK:
            return True
        changed = False
        qualified_protocols = {
            f"{module.module}.{name}": protocol
            for module in modules.values()
            for name, protocol in module.protocol_bindings.items()
        }
        for module in modules.values():
            candidates = dict(module.protocol_bindings)
            candidate_owner_names = module.candidate_owner_names
            unresolved_candidates = candidate_owner_names.intersection(
                module.unresolved_binding_names
            )
            annotated_non_http = _http_non_http_annotated_parameter_names(
                module,
                qualified_protocols=qualified_protocols,
            )
            trusted_annotated_non_http = (
                annotated_non_http - module.route_decorator_owner_names
            )
            for name in unresolved_candidates.intersection(trusted_annotated_non_http):
                candidates[name] = _merge_http_protocol(
                    candidates.get(name),
                    _NON_HTTP_ROUTER_PROTOCOL,
                )
            for name in unresolved_candidates - trusted_annotated_non_http:
                candidates[name] = _merge_http_protocol(
                    candidates.get(name),
                    _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL,
                )
            for name, target in module.import_bindings:
                protocol = _http_protocol_for_target(
                    target,
                    module=module,
                    qualified_protocols=qualified_protocols,
                )
                if protocol is not None:
                    candidates[name] = _merge_http_protocol(
                        candidates.get(name),
                        protocol,
                    )
                elif taint_unresolved_imports and (
                    name in candidate_owner_names
                    or name == "router"
                    or name.endswith("_router")
                    or name in candidates
                ):
                    candidates[name] = _merge_http_protocol(
                        candidates.get(name),
                        _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL,
                    )
            for name, target in module.bindings.items():
                protocol = _http_protocol_for_target(
                    target,
                    module=module,
                    qualified_protocols=qualified_protocols,
                )
                if protocol is not None:
                    candidates[name] = _merge_http_protocol(
                        candidates.get(name),
                        protocol,
                    )
            for class_definition in module.class_definitions:
                for base in class_definition.bases:
                    protocol = _http_expression_protocol(
                        base,
                        module=module,
                        qualified_protocols=qualified_protocols,
                    )
                    if protocol is not None:
                        candidates[class_definition.name] = _merge_http_protocol(
                            candidates.get(class_definition.name),
                            _derived_http_protocol(protocol),
                        )
            for assignment in module.assignments:
                for target in _assignment_targets(assignment):
                    for paired_target, paired_value in _http_assignment_pairs(
                        target,
                        assignment.value,
                    ):
                        lineage_work += 1
                        if lineage_work > _HTTP_SCAN_MAX_LINEAGE_WORK:
                            return True
                        protocol = _http_value_protocol(
                            paired_value,
                            module=module,
                            qualified_protocols=qualified_protocols,
                        )
                        binding_names = _http_assignment_names(paired_target)
                        resolved_target = _http_expression_name(
                            paired_target,
                            module.bindings,
                            module.constants,
                        )
                        if resolved_target is not None and isinstance(
                            paired_target,
                            (ast.Attribute, ast.Subscript),
                        ):
                            binding_names.add(resolved_target)
                        for name in binding_names:
                            lineage_work += 1
                            if lineage_work > _HTTP_SCAN_MAX_LINEAGE_WORK:
                                return True
                            if (
                                isinstance(paired_target, ast.Name)
                                and id(paired_target) in module.shadowed_name_ids
                                and paired_target.id in module.bindings
                            ):
                                continue
                            if (
                                id(assignment) in module.top_level_statement_ids
                                and module.final_top_level_assignments.get(name)
                                not in {None, id(assignment)}
                            ):
                                continue
                            binding_protocol = protocol
                            if (
                                binding_protocol is None
                                and not (
                                    isinstance(paired_value, ast.Constant)
                                    and paired_value.value is None
                                )
                                and (
                                    name in candidate_owner_names
                                    or name == "router"
                                    or name.endswith("_router")
                                    or name in candidates
                                )
                            ):
                                binding_protocol = _merge_http_protocol(
                                    candidates.get(name),
                                    (
                                        _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL
                                        if isinstance(paired_value, ast.Call)
                                        else _AMBIGUOUS_HTTP_ROUTER_PROTOCOL
                                    ),
                                )
                            if binding_protocol is None:
                                continue
                            candidates[name] = _merge_http_protocol(
                                candidates.get(name),
                                binding_protocol,
                            )
                            if len(candidates) > _HTTP_SCAN_MAX_PROTOCOL_BINDINGS:
                                return True
            if candidates != module.protocol_bindings:
                module.protocol_bindings = candidates
                changed = True
        if not changed:
            if taint_unresolved_imports:
                return False
            taint_unresolved_imports = True
    return True


def _is_apirouter_call(call: ast.Call, module: _HttpSourceModule) -> bool:
    return (
        _http_expression_protocol(call.func, module=module) == _FASTAPI_ROUTER_PROTOCOL
    )


def _is_fastapi_call(call: ast.Call, module: _HttpSourceModule) -> bool:
    return _http_expression_protocol(call.func, module=module) == _FASTAPI_APP_PROTOCOL


def _router_constructor_assignments(module: _HttpSourceModule) -> dict[str, ast.Call]:
    constructors: dict[str, ast.Call] = {}
    for statement in module.tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
            continue
        name = _simple_assignment_name(statement)
        value = statement.value
        if name and isinstance(value, ast.Call) and _is_apirouter_call(value, module):
            constructors[name] = value
    return constructors


def _constructor_can_inject_routes(call: ast.Call, *, protocol: str) -> bool:
    if any(keyword.arg in {None, "routes"} for keyword in call.keywords):
        return True
    return protocol == _FASTAPI_ROUTER_PROTOCOL and bool(call.args)


def _route_owner_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
            return node.slice.value
    return None


def _looks_like_router_owner(
    node: ast.AST,
    *,
    router_names: set[str],
    app_name: str,
    non_http_router_names: set[str] | None = None,
) -> bool:
    owner = _route_owner_name(node)
    return bool(
        owner
        and owner not in (non_http_router_names or set())
        and (
            owner == app_name
            or owner in router_names
            or owner == "router"
            or owner.endswith("_router")
        )
    )


def _direct_route_decorators(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    router_names: set[str],
    app_name: str,
    non_http_router_names: set[str],
) -> tuple[tuple[ast.Call, ast.Attribute], ...]:
    found: list[tuple[ast.Call, ast.Attribute]] = []
    for decorator in node.decorator_list:
        if (
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr in _ROUTE_METHODS
            and _looks_like_router_owner(
                decorator.func.value,
                router_names=router_names,
                app_name=app_name,
                non_http_router_names=non_http_router_names,
            )
        ):
            found.append((decorator, decorator.func))
    return tuple(found)


def _route_method_decorators(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[tuple[ast.Call, ast.Attribute], ...]:
    return tuple(
        (decorator, decorator.func)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr in _ROUTE_METHODS
    )


def _contains_proven_fastapi_endpoint_owner(
    node: ast.AST,
    *,
    module: _HttpSourceModule,
) -> bool:
    return any(
        _http_expression_protocol(candidate, module=module)
        in {
            _FASTAPI_APP_INSTANCE_PROTOCOL,
            _FASTAPI_ROUTER_INSTANCE_PROTOCOL,
        }
        for candidate in ast.walk(node)
        if isinstance(candidate, ast.expr)
    )


def _http_endpoint_definitions_from_module(
    module: _HttpSourceModule,
    *,
    app_name: str,
) -> tuple[HttpEndpointDefinition, ...]:
    definitions: list[HttpEndpointDefinition] = []
    for node in ast.walk(module.tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for _decorator, route_attribute in _direct_route_decorators(
            node,
            router_names=module.router_names | _http_router_candidate_names(module),
            app_name=app_name,
            non_http_router_names=_non_http_router_names(module),
        ):
            definitions.append(
                HttpEndpointDefinition(
                    module.relative_path,
                    node.lineno,
                    node.col_offset,
                    ast.unparse(route_attribute.value),
                    route_attribute.attr,
                    node.name,
                )
            )
    return tuple(sorted(definitions))


def _load_http_source_modules(
    root_path: Path,
    *,
    policy: HttpCompositionPolicy,
) -> tuple[dict[str, _HttpSourceModule], list[ArchitectureViolation]]:
    modules: dict[str, _HttpSourceModule] = {}
    violations: list[ArchitectureViolation] = []
    ast_node_count = 0
    resource_exhausted = False
    for path in _iter_python_files(root_path):
        if len(modules) >= _HTTP_SCAN_MAX_MODULES:
            resource_exhausted = True
            break
        relative_path = path.relative_to(root_path).as_posix()
        module_name, is_package = _module_name(
            path,
            root=root_path,
            package=policy.package,
        )
        tree, parse_violations = _parse_file(path, display_path=relative_path)
        violations.extend(parse_violations)
        if tree is None:
            continue
        nodes = tuple(ast.walk(tree))
        ast_node_count += len(nodes)
        if ast_node_count > _HTTP_SCAN_MAX_AST_NODES:
            resource_exhausted = True
            break
        bindings, initial_constants = _module_bindings(
            tree,
            current_module=module_name,
            current_is_package=is_package,
        )
        route_decorator_owner_names = _http_route_decorator_owner_names(
            tree, nodes=nodes
        )
        module = _HttpSourceModule(
            path=path,
            relative_path=relative_path,
            module=module_name,
            is_package=is_package,
            tree=tree,
            bindings=bindings,
            constants=_http_constants(tree, initial_constants, nodes=nodes),
            router_names=set(),
            protocol_bindings={},
            qualified_protocols={},
            non_http_router_prefixes=policy.non_http_router_prefixes,
            shadowed_name_ids=_http_shadowed_name_ids(tree, nodes=nodes),
            nodes=nodes,
            route_decorator_owner_names=route_decorator_owner_names,
            candidate_owner_names=_http_candidate_owner_names(tree, nodes=nodes),
            unresolved_binding_names=_http_unresolved_binding_names(tree, nodes=nodes),
            import_bindings=(),
            class_definitions=tuple(
                node for node in nodes if isinstance(node, ast.ClassDef)
            ),
            assignments=tuple(
                node
                for node in nodes
                if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr))
                and node.value is not None
            ),
            final_top_level_assignments=_http_final_top_level_assignments(tree),
            top_level_statement_ids={id(statement) for statement in tree.body},
            expression_protocol_nodes={},
        )
        module.import_bindings = tuple(_http_import_bindings(module))
        modules[relative_path] = module
    if resource_exhausted or _populate_http_protocol_lineage(modules):
        violations.append(
            ArchitectureViolation(
                policy.main_module,
                1,
                "http-scan-resource-limit",
                "HTTP composition scan exceeded its static analysis resource budget",
            )
        )
    qualified_protocols = {
        f"{module.module}.{name}": protocol
        for module in modules.values()
        for name, protocol in module.protocol_bindings.items()
    }
    for module in modules.values():
        module.qualified_protocols = qualified_protocols
        module.router_names.update(_router_constructor_assignments(module))
    return modules, violations


def find_http_endpoint_definitions(
    root: str | Path,
    *,
    policy: HttpCompositionPolicy,
) -> tuple[HttpEndpointDefinition, ...]:
    """Recursively inventory direct FastAPI endpoint decorators.

    Parse errors are reported by :func:`find_http_composition_violations`.
    This function returns the successfully parsed inventory so applications
    can freeze the exact path, source location, router, method and endpoint.
    """

    root_path = Path(root)
    if not root_path.is_dir():
        raise ValueError("HTTP composition root must be a directory")
    modules, _violations = _load_http_source_modules(root_path, policy=policy)
    definitions = (
        definition
        for module in modules.values()
        for definition in _http_endpoint_definitions_from_module(
            module,
            app_name=policy.app_name,
        )
    )
    return tuple(sorted(definitions))


def _legacy_route_path(relative_path: str, *, http_directory: str) -> bool:
    path = PurePath(relative_path)
    stem = path.stem
    inside_http = _is_relative_to_directory(relative_path, http_directory)
    if any(part in {"route", "routes"} for part in path.parts[:-1]):
        return True
    if stem in {"route", "routes"} or stem.endswith(("_route", "_routes")):
        return True
    return not inside_http and (stem == "router" or stem.endswith("_router"))


def _exports_non_http_router(module: _HttpSourceModule) -> bool:
    return any(
        protocol == _NON_HTTP_ROUTER_PROTOCOL
        and (name == "router" or name.endswith("_router"))
        for name, protocol in module.protocol_bindings.items()
    )


def _dependency_facade_path(
    relative_path: str,
    *,
    dependencies_module: str,
    transport_directory: str,
) -> bool:
    if relative_path == dependencies_module:
        return False
    stem = PurePath(relative_path).stem
    dependency_name = stem in {"deps", "dependencies"} or stem.endswith(
        ("_deps", "_dependencies")
    )
    if not dependency_name:
        return False
    return len(PurePath(relative_path).parts) == 1 or _is_relative_to_directory(
        relative_path,
        transport_directory,
    )


def _legacy_route_module(module: str, *, package: str, http_package: str) -> bool:
    if not _matches_prefix(module, package):
        return False
    relative = module.removeprefix(package).lstrip(".")
    if not relative:
        return False
    parts = relative.split(".")
    terminal = parts[-1]
    if any(part in {"route", "routes"} for part in parts):
        return True
    if terminal.endswith(("_route", "_routes")):
        return True
    return not _matches_prefix(module, http_package) and (
        terminal == "router" or terminal.endswith("_router")
    )


def _is_legacy_route_import(
    node: ast.Import | ast.ImportFrom,
    imported: str,
    *,
    module: _HttpSourceModule,
    package: str,
    http_package: str,
    qualified_protocols: dict[str, str],
    non_http_router_modules: frozenset[str],
) -> bool:
    if (
        qualified_protocols.get(imported) == _NON_HTTP_ROUTER_PROTOCOL
        or imported in non_http_router_modules
    ):
        return False
    if isinstance(node, ast.Import):
        return _legacy_route_module(
            imported,
            package=package,
            http_package=http_package,
        )
    imported_from = _resolve_import_from(
        node,
        current_module=module.module,
        current_is_package=module.is_package,
    )
    if imported == imported_from:
        return _legacy_route_module(
            imported,
            package=package,
            http_package=http_package,
        )
    symbol = imported.rsplit(".", maxsplit=1)[-1]
    return bool(
        imported_from
        and _matches_prefix(imported_from, package)
        and not _matches_prefix(imported_from, http_package)
        and symbol in {"route", "router", "routes"}
    )


def _top_level_call_ids(tree: ast.Module) -> set[int]:
    return {
        id(statement.value)
        for statement in tree.body
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call)
    }


def _is_safe_composition_value(
    node: ast.AST,
    *,
    module: _HttpSourceModule,
    router_names: set[str],
    allow_router_reference: bool = False,
) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return allow_router_reference or node.id not in router_names
    if isinstance(node, ast.Attribute):
        return node.attr not in _ROUTE_METHODS | _ROUTE_MUTATION_METHODS | {"routes"}
    if isinstance(node, (ast.List, ast.Set, ast.Tuple)):
        return all(
            _is_safe_composition_value(
                element,
                module=module,
                router_names=router_names,
                allow_router_reference=allow_router_reference,
            )
            for element in node.elts
        )
    if isinstance(node, ast.Dict):
        return all(
            (
                key is None
                or _is_safe_composition_value(
                    key,
                    module=module,
                    router_names=router_names,
                    allow_router_reference=allow_router_reference,
                )
            )
            and _is_safe_composition_value(
                value,
                module=module,
                router_names=router_names,
                allow_router_reference=allow_router_reference,
            )
            for key, value in zip(node.keys, node.values, strict=True)
        )
    if isinstance(node, ast.Call):
        target = _http_expression_name(node.func, module.bindings, module.constants)
        if not target or target.rsplit(".", maxsplit=1)[-1] not in {
            "APIRouter",
            "Depends",
            "Security",
        }:
            return False
        return all(
            _is_safe_composition_value(
                value,
                module=module,
                router_names=router_names,
                allow_router_reference=allow_router_reference,
            )
            for value in (
                *node.args,
                *(keyword.value for keyword in node.keywords),
            )
        )
    return False


def _reflective_route_wiring_violations(
    module: _HttpSourceModule,
) -> list[ArchitectureViolation]:
    violations: list[ArchitectureViolation] = []

    def reflected_names(arguments: Iterable[ast.AST]) -> set[str]:
        return {
            value
            for argument in arguments
            if (value := _http_constant_string(argument, module.constants)) is not None
        }.intersection(_ROUTE_REFLECTION_NAMES)

    def proven_owner(expressions: Iterable[ast.AST]) -> bool:
        return any(
            _contains_proven_fastapi_endpoint_owner(
                expression,
                module=module,
            )
            for expression in expressions
        )

    def reflected_constructor(expression: ast.AST) -> bool:
        return _http_expression_protocol(expression, module=module) in (
            _HTTP_APP_PROTOCOLS | _HTTP_ROUTE_PROTOCOLS | _HTTP_ROUTER_PROTOCOLS
        )

    def add_violation(node: ast.AST, name: str) -> None:
        violations.append(
            ArchitectureViolation(
                module.relative_path,
                getattr(node, "lineno", 1),
                "http-route-reflection",
                f"reflects route attribute {name!r}",
            )
        )

    for node in ast.walk(module.tree):
        if isinstance(node, ast.Call):
            target = _http_expression_name(
                node.func,
                module.bindings,
                module.constants,
            )
            terminal = target.rsplit(".", maxsplit=1)[-1] if target else None
            if terminal in {"getattr", "setattr", "__getattribute__"}:
                forbidden = sorted(reflected_names(node.args))
                owner_expressions: tuple[ast.AST, ...] = tuple(node.args[:1])
                if terminal == "__getattribute__" and isinstance(
                    node.func,
                    ast.Attribute,
                ):
                    owner_expressions = (node.func.value, *owner_expressions)
                if forbidden and (
                    proven_owner(owner_expressions) or reflected_constructor(node)
                ):
                    add_violation(node, forbidden[0])
            if isinstance(node.func, ast.Call):
                factory = _http_expression_name(
                    node.func.func,
                    module.bindings,
                    module.constants,
                )
                factory_terminal = (
                    factory.rsplit(".", maxsplit=1)[-1] if factory else None
                )
                if factory_terminal in {"attrgetter", "methodcaller"}:
                    forbidden = sorted(reflected_names(node.func.args))
                    if forbidden and proven_owner(node.args):
                        add_violation(node, forbidden[0])
        elif isinstance(node, ast.Subscript):
            key = _http_constant_string(node.slice, module.constants)
            if key in _ROUTE_REFLECTION_NAMES and (
                proven_owner((node.value,)) or reflected_constructor(node)
            ):
                add_violation(node, key)
    return violations


def _dynamic_http_facade_violations(
    module: _HttpSourceModule,
    *,
    package: str,
    http_package: str,
) -> list[ArchitectureViolation]:
    violations: list[ArchitectureViolation] = []
    for statement in module.tree.body:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            statement.name == "__getattr__"
        ):
            violations.append(
                ArchitectureViolation(
                    module.relative_path,
                    statement.lineno,
                    "dynamic-module-facade",
                    "module-level __getattr__ can publish untracked route aliases",
                )
            )

    for node in ast.walk(module.tree):
        if isinstance(node, ast.Call):
            target = _http_expression_name(
                node.func,
                module.bindings,
                module.constants,
            )
            terminal = target.rsplit(".", maxsplit=1)[-1] if target else None
            if terminal not in {"__import__", "import_module"} or not node.args:
                continue
            imported = _http_constant_string(node.args[0], module.constants)
            if imported and (
                _matches_prefix(imported, http_package)
                or imported == f"{package}.main"
                or _legacy_route_module(
                    imported,
                    package=package,
                    http_package=http_package,
                )
            ):
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "dynamic-module-facade",
                        f"dynamically imports composition module {imported!r}",
                    )
                )
        elif isinstance(node, ast.Subscript):
            owner = _http_expression_name(
                node.value,
                module.bindings,
                module.constants,
            )
            key = _http_constant_string(node.slice, module.constants)
            if owner == "sys.modules" and (
                (key is None and isinstance(node.ctx, ast.Store))
                or (
                    key is not None
                    and _matches_prefix(key, package)
                    and (
                        _matches_prefix(key, http_package)
                        or key == f"{package}.main"
                        or _legacy_route_module(
                            key,
                            package=package,
                            http_package=http_package,
                        )
                    )
                )
            ):
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "dynamic-module-facade",
                        "accesses an application composition module through sys.modules",
                    )
                )
            globals_target = (
                _http_expression_name(
                    node.value.func,
                    module.bindings,
                    module.constants,
                )
                if isinstance(node.value, ast.Call)
                else None
            )
            if (
                isinstance(node.ctx, ast.Store)
                and key is not None
                and globals_target in {"globals", "builtins.globals"}
                and (
                    key in module.protocol_bindings
                    or key == "app"
                    or key == "router"
                    or key.endswith("_router")
                )
            ):
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "dynamic-module-facade",
                        f"reflectively overwrites composition binding {key!r}",
                    )
                )
            if key == "__getattr__" and globals_target in {
                "globals",
                "builtins.globals",
            }:
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "dynamic-module-facade",
                        "reflectively publishes module-level __getattr__",
                    )
                )
    return violations


def _router_export_violations(
    module: _HttpSourceModule,
) -> list[ArchitectureViolation]:
    violations: list[ArchitectureViolation] = []
    for node in ast.walk(module.tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in _assignment_targets(node):
                if isinstance(target, ast.Name) and (
                    target.id == "router" or target.id.endswith("_router")
                ):
                    if (
                        module.protocol_bindings.get(target.id)
                        == _NON_HTTP_ROUTER_PROTOCOL
                    ):
                        continue
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "dependency-http-ownership",
                            f"exports router binding {target.id!r}",
                        )
                    )
                elif isinstance(target, ast.Subscript):
                    key = _http_constant_string(target.slice, module.constants)
                    if key and (key == "router" or key.endswith("_router")):
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "dependency-http-ownership",
                                f"reflectively exports router binding {key!r}",
                            )
                        )
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for imported in node.names:
                name = imported.asname or imported.name.rsplit(".", maxsplit=1)[-1]
                if module.protocol_bindings.get(name) == _NON_HTTP_ROUTER_PROTOCOL:
                    continue
                if name == "APIRouter" or name == "router" or name.endswith("_router"):
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "dependency-http-ownership",
                            f"imports router binding {name!r}",
                        )
                    )
        elif isinstance(node, ast.Call):
            target = _http_expression_name(
                node.func,
                module.bindings,
                module.constants,
            )
            terminal = target.rsplit(".", maxsplit=1)[-1] if target else ""
            protocol = _http_expression_protocol(node.func, module=module)
            if protocol in _HTTP_ROUTER_PROTOCOLS | _HTTP_ROUTE_PROTOCOLS or (
                terminal.startswith("create_") and terminal.endswith("_router")
            ):
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "dependency-http-ownership",
                        f"constructs HTTP router through {terminal or '<dynamic>'!r}",
                    )
                )
    return violations


def _included_http_module(
    node: ast.AST,
    *,
    module: _HttpSourceModule,
    known_modules: frozenset[str],
) -> str | None:
    resolved = _http_expression_name(node, module.bindings, module.constants)
    if not resolved:
        return None
    return next(
        (
            candidate
            for candidate in sorted(
                known_modules,
                key=lambda value: (-len(value), value),
            )
            if _matches_prefix(resolved, candidate)
        ),
        None,
    )


def _http_module_relative_path(
    definition: HttpEndpointDefinition,
    *,
    http_directory: str,
) -> str:
    return PurePath(definition.path).relative_to(PurePath(http_directory)).as_posix()


def find_http_composition_violations(
    root: str | Path,
    *,
    policy: HttpCompositionPolicy,
) -> tuple[ArchitectureViolation, ...]:
    """Enforce one recursive, statically composed FastAPI HTTP namespace.

    The scan rejects legacy route/dependency facades, route ownership outside
    ``transport/http``, indirect/reflected registration, an app composition
    root that includes anything except the canonical aggregator, endpoint
    definitions in aggregator modules, and endpoint modules not reachable
    through static ``include_router`` composition.
    """

    root_path = Path(root)
    if not root_path.is_dir():
        raise ValueError("HTTP composition root must be a directory")

    modules, violations = _load_http_source_modules(root_path, policy=policy)
    qualified_protocols = {
        f"{module.module}.{name}": protocol
        for module in modules.values()
        for name, protocol in module.protocol_bindings.items()
    }
    non_http_router_modules = frozenset(
        module.module for module in modules.values() if _exports_non_http_router(module)
    )
    required_paths = (
        policy.main_module,
        policy.dependencies_module,
        policy.aggregator_module,
    )
    for relative_path in required_paths:
        if relative_path not in modules:
            violations.append(
                ArchitectureViolation(
                    relative_path,
                    1,
                    "http-layout",
                    "required canonical source module is missing or invalid",
                )
            )

    http_root = root_path / policy.http_directory
    actual_http_modules = tuple(
        path.relative_to(http_root).as_posix() for path in _iter_python_files(http_root)
    )
    if policy.expected_http_modules is not None:
        expected = frozenset(policy.expected_http_modules)
        actual = frozenset(actual_http_modules)
        for relative_path in sorted(expected - actual):
            violations.append(
                ArchitectureViolation(
                    f"{policy.http_directory}/{relative_path}",
                    1,
                    "http-module-inventory",
                    "expected HTTP module is missing",
                )
            )
        for relative_path in sorted(actual - expected):
            violations.append(
                ArchitectureViolation(
                    f"{policy.http_directory}/{relative_path}",
                    1,
                    "http-module-inventory",
                    "unreviewed HTTP module is present",
                )
            )

    http_package = _relative_module_name(
        f"{policy.http_directory}/__init__.py",
        package=policy.package,
    )
    aggregator_package = _relative_module_name(
        policy.aggregator_module,
        package=policy.package,
    )
    relevant_dynamic_paths = {
        policy.main_module,
        policy.dependencies_module,
    }

    for relative_path, module in modules.items():
        inside_http = _is_relative_to_directory(
            relative_path,
            policy.http_directory,
        )
        if (
            policy.reject_legacy_route_modules
            and _legacy_route_path(
                relative_path,
                http_directory=policy.http_directory,
            )
            and not _exports_non_http_router(module)
        ):
            violations.append(
                ArchitectureViolation(
                    relative_path,
                    1,
                    "legacy-route-module",
                    "legacy or facade route module is outside the canonical namespace",
                )
            )
        if policy.reject_dependency_facades and _dependency_facade_path(
            relative_path,
            dependencies_module=policy.dependencies_module,
            transport_directory=policy.transport_directory,
        ):
            violations.append(
                ArchitectureViolation(
                    relative_path,
                    1,
                    "dependency-facade",
                    "dependency factory must live only in the canonical transport module",
                )
            )

        for import_node, imported in _static_imports(
            module.tree,
            current_module=module.module,
            current_is_package=module.is_package,
        ):
            if not inside_http and imported == "fastapi.APIRouter":
                violations.append(
                    ArchitectureViolation(
                        relative_path,
                        getattr(import_node, "lineno", 1),
                        "http-router-location",
                        "imports APIRouter outside transport/http",
                    )
                )
            if policy.reject_legacy_route_modules and _is_legacy_route_import(
                import_node,
                imported,
                module=module,
                package=policy.package,
                http_package=http_package,
                qualified_protocols=qualified_protocols,
                non_http_router_modules=non_http_router_modules,
            ):
                violations.append(
                    ArchitectureViolation(
                        relative_path,
                        getattr(import_node, "lineno", 1),
                        "legacy-route-import",
                        f"imports legacy route module {imported!r}",
                    )
                )
            if (
                relative_path != policy.main_module
                and not inside_http
                and _matches_prefix(imported, http_package)
            ):
                violations.append(
                    ArchitectureViolation(
                        relative_path,
                        getattr(import_node, "lineno", 1),
                        "http-facade-import",
                        f"imports HTTP adapter outside the canonical namespace: {imported!r}",
                    )
                )
            if (
                relative_path != policy.main_module
                and imported == f"{policy.package}.main"
            ):
                violations.append(
                    ArchitectureViolation(
                        relative_path,
                        getattr(import_node, "lineno", 1),
                        "composition-root-import",
                        "application module imports main composition root",
                    )
                )

        violations.extend(
            _dynamic_http_facade_violations(
                module,
                package=policy.package,
                http_package=http_package,
            )
        )

        if policy.reject_dynamic_imports and (
            relative_path in relevant_dynamic_paths or inside_http
        ):
            violations.extend(
                _dynamic_import_violations(
                    module.tree,
                    path=relative_path,
                    current_module=module.module,
                    current_is_package=module.is_package,
                    reject_reflective_imports=True,
                )
            )
            violations.extend(
                _wildcard_import_violations(
                    module.tree,
                    path=relative_path,
                    current_module=module.module,
                    current_is_package=module.is_package,
                )
            )
        if policy.reject_reflective_route_wiring and (
            relative_path in relevant_dynamic_paths or inside_http
        ):
            violations.extend(_reflective_route_wiring_violations(module))

        if relative_path == policy.dependencies_module:
            violations.extend(_router_export_violations(module))

    definitions = tuple(
        sorted(
            definition
            for module in modules.values()
            for definition in _http_endpoint_definitions_from_module(
                module,
                app_name=policy.app_name,
            )
        )
    )
    endpoint_modules = frozenset(
        _http_module_relative_path(
            definition,
            http_directory=policy.http_directory,
        )
        for definition in definitions
        if _is_relative_to_directory(definition.path, policy.http_directory)
    )
    if policy.expected_endpoint_modules is not None:
        expected = frozenset(policy.expected_endpoint_modules)
        for relative_path in sorted(expected - endpoint_modules):
            violations.append(
                ArchitectureViolation(
                    f"{policy.http_directory}/{relative_path}",
                    1,
                    "http-endpoint-inventory",
                    "expected endpoint module has no static endpoint",
                )
            )
        for relative_path in sorted(endpoint_modules - expected):
            violations.append(
                ArchitectureViolation(
                    f"{policy.http_directory}/{relative_path}",
                    1,
                    "http-endpoint-inventory",
                    "unreviewed endpoint module is present",
                )
            )

    allowed_route_attributes: set[int] = set()
    allowed_owner_argument_calls: set[int] = set()
    for module in modules.values():
        inside_http = _is_relative_to_directory(
            module.relative_path,
            policy.http_directory,
        )
        is_router_module = PurePath(module.relative_path).name == "router.py"
        is_package_module = PurePath(module.relative_path).name == "__init__.py"
        module_level_definitions = {
            id(statement)
            for statement in module.tree.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for node in ast.walk(module.tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            direct_route_attributes = {
                id(route_attribute)
                for _decorator, route_attribute in _direct_route_decorators(
                    node,
                    router_names=module.router_names
                    | _http_router_candidate_names(module),
                    app_name=policy.app_name,
                    non_http_router_names=_non_http_router_names(module),
                )
            }
            for _decorator, route_attribute in _route_method_decorators(node):
                if (
                    _http_expression_protocol(
                        route_attribute.value,
                        module=module,
                    )
                    == _NON_HTTP_ROUTER_PROTOCOL
                ):
                    continue
                direct_candidate = id(route_attribute) in direct_route_attributes
                if (
                    direct_candidate
                    and inside_http
                    and not is_router_module
                    and not is_package_module
                    and id(node) in module_level_definitions
                    and isinstance(route_attribute.value, ast.Name)
                    and route_attribute.value.id in module.router_names
                ):
                    allowed_route_attributes.add(id(route_attribute))
                    continue
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        node.lineno,
                        "http-endpoint-location",
                        "endpoint must use a direct local router in a transport/http feature module",
                    )
                )

    graph: dict[str, set[str]] = {}
    http_modules = {
        module.module: module
        for module in modules.values()
        if _is_relative_to_directory(
            module.relative_path,
            policy.http_directory,
        )
    }
    known_http_modules = frozenset(http_modules)
    for module_name, module in http_modules.items():
        graph[module_name] = set()
        top_level_calls = _top_level_call_ids(module.tree)
        included_sources: set[str] = set()
        for call in (
            node for node in ast.walk(module.tree) if isinstance(node, ast.Call)
        ):
            if not (
                isinstance(call.func, ast.Attribute)
                and call.func.attr == "include_router"
            ):
                continue
            if (
                _http_expression_protocol(call.func.value, module=module)
                == _NON_HTTP_ROUTER_PROTOCOL
            ):
                continue
            owner_ok = (
                isinstance(call.func.value, ast.Name)
                and call.func.value.id in module.router_names
            )
            if id(call) not in top_level_calls or not owner_ok or len(call.args) != 1:
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        call.lineno,
                        "http-router-registration",
                        "include_router must be one direct top-level call on a local router",
                    )
                )
                continue
            allowed_route_attributes.add(id(call.func))
            allowed_owner_argument_calls.add(id(call))
            source_key = ast.dump(call.args[0], include_attributes=False)
            if source_key in included_sources:
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        call.lineno,
                        "http-router-registration",
                        "includes the same router more than once",
                    )
                )
            included_sources.add(source_key)
            target = _included_http_module(
                call.args[0],
                module=module,
                known_modules=known_http_modules,
            )
            local_router_source = (
                isinstance(call.args[0], ast.Name)
                and call.args[0].id in module.router_names
            )
            if target is None and not local_router_source:
                violations.append(
                    ArchitectureViolation(
                        module.relative_path,
                        call.lineno,
                        "http-router-registration",
                        "included router must come from a statically known transport/http module",
                    )
                )
            elif target is not None and target != module_name:
                graph[module_name].add(target)

    main_module = modules.get(policy.main_module)
    allowed_fastapi_constructors: set[int] = set()
    if main_module is not None:
        app_constructors: list[ast.Call] = []
        for statement in main_module.tree.body:
            if not isinstance(statement, (ast.Assign, ast.AnnAssign)):
                continue
            if _simple_assignment_name(statement) != policy.app_name:
                continue
            if isinstance(statement.value, ast.Call) and _is_fastapi_call(
                statement.value,
                main_module,
            ):
                app_constructors.append(statement.value)
                allowed_fastapi_constructors.add(id(statement.value))
        if len(app_constructors) != 1:
            violations.append(
                ArchitectureViolation(
                    policy.main_module,
                    app_constructors[0].lineno if app_constructors else 1,
                    "main-app-construction",
                    "main must construct the canonical FastAPI app exactly once",
                )
            )

        expected_aggregator_module = aggregator_package
        canonical_imports: list[tuple[ast.ImportFrom, str]] = []
        for statement in main_module.tree.body:
            if not isinstance(statement, ast.ImportFrom):
                continue
            imported_module = _resolve_import_from(
                statement,
                current_module=main_module.module,
                current_is_package=main_module.is_package,
            )
            if imported_module != expected_aggregator_module:
                continue
            for imported in statement.names:
                if imported.name == policy.aggregator_export:
                    canonical_imports.append(
                        (statement, imported.asname or imported.name)
                    )
        if len(canonical_imports) != 1:
            violations.append(
                ArchitectureViolation(
                    policy.main_module,
                    canonical_imports[0][0].lineno if canonical_imports else 1,
                    "main-http-import",
                    "main must import the canonical aggregator export exactly once",
                )
            )
            local_aggregator = None
        else:
            local_aggregator = canonical_imports[0][1]

        allowed_http_imports = {
            expected_aggregator_module,
            f"{expected_aggregator_module}.{policy.aggregator_export}",
        }
        for import_node, imported in _static_imports(
            main_module.tree,
            current_module=main_module.module,
            current_is_package=main_module.is_package,
        ):
            if (
                _matches_prefix(imported, http_package)
                and imported not in allowed_http_imports
            ):
                violations.append(
                    ArchitectureViolation(
                        policy.main_module,
                        getattr(import_node, "lineno", 1),
                        "main-http-import",
                        f"main imports noncanonical HTTP module {imported!r}",
                    )
                )

        canonical_calls: list[ast.Call] = []
        for statement in main_module.tree.body:
            if not (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Call)
            ):
                continue
            call = statement.value
            if not (
                isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id == policy.app_name
                and call.func.attr == "include_router"
                and len(call.args) == 1
                and isinstance(call.args[0], ast.Name)
                and call.args[0].id == local_aggregator
            ):
                continue
            canonical_calls.append(call)
            allowed_route_attributes.add(id(call.func))
            allowed_owner_argument_calls.add(id(call))
        if len(canonical_calls) != 1:
            violations.append(
                ArchitectureViolation(
                    policy.main_module,
                    canonical_calls[0].lineno if canonical_calls else 1,
                    "main-http-registration",
                    "main must include only the canonical aggregator exactly once",
                )
            )

        for statement in main_module.tree.body:
            value = getattr(statement, "value", None)
            if not isinstance(value, ast.Call):
                continue
            target = _http_expression_name(
                value.func,
                main_module.bindings,
                main_module.constants,
            )
            terminal = target.rsplit(".", maxsplit=1)[-1] if target else ""
            if target and "." in target and terminal in _HTTP_DIRECT_APP_OWNER_CALLS:
                allowed_owner_argument_calls.add(id(value))

    aggregator = modules.get(policy.aggregator_module)
    composition_modules = tuple(
        module
        for module in http_modules.values()
        if PurePath(module.relative_path).name == "router.py"
    )
    for composition_module in composition_modules:
        constructors = _router_constructor_assignments(composition_module)
        if policy.aggregator_export not in constructors:
            violations.append(
                ArchitectureViolation(
                    composition_module.relative_path,
                    1,
                    "http-aggregator-shape",
                    f"aggregator must construct {policy.aggregator_export!r} with APIRouter",
                )
            )
        for statement in composition_module.tree.body:
            if (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                continue
            if isinstance(statement, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                name = _simple_assignment_name(statement)
                value = statement.value
                if (
                    name is not None
                    and value is not None
                    and _is_safe_composition_value(
                        value,
                        module=composition_module,
                        router_names=composition_module.router_names,
                    )
                ):
                    continue
            if (
                isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Call)
                and isinstance(statement.value.func, ast.Attribute)
                and statement.value.func.attr == "include_router"
                and id(statement.value.func) in allowed_route_attributes
                and all(
                    _is_safe_composition_value(
                        value,
                        module=composition_module,
                        router_names=composition_module.router_names,
                        allow_router_reference=True,
                    )
                    for value in (
                        *statement.value.args,
                        *(keyword.value for keyword in statement.value.keywords),
                    )
                )
            ):
                continue
            violations.append(
                ArchitectureViolation(
                    composition_module.relative_path,
                    getattr(statement, "lineno", 1),
                    "http-aggregator-shape",
                    "aggregator may contain only imports, static router setup and include_router calls",
                )
            )

    for module in modules.values():
        inside_http = _is_relative_to_directory(
            module.relative_path,
            policy.http_directory,
        )
        constructors = _router_constructor_assignments(module)
        for node in ast.walk(module.tree):
            if isinstance(node, ast.Attribute):
                if node.attr in _ROUTE_MUTATION_METHODS:
                    if (
                        _http_expression_protocol(node.value, module=module)
                        == _NON_HTTP_ROUTER_PROTOCOL
                    ):
                        continue
                    if id(node) not in allowed_route_attributes:
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "http-route-alias",
                                f"uses noncanonical or indirect {node.attr!r} wiring",
                            )
                        )
                elif node.attr == "routes" and _looks_like_router_owner(
                    node.value,
                    router_names=module.router_names
                    | _http_router_candidate_names(module),
                    app_name=policy.app_name,
                    non_http_router_names=_non_http_router_names(module),
                ):
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-routes-mutation",
                            "accesses a router routes collection directly",
                        )
                    )
                elif (
                    node.attr in _ROUTE_METHODS
                    and _contains_proven_fastapi_endpoint_owner(
                        node.value,
                        module=module,
                    )
                    and id(node) not in allowed_route_attributes
                ):
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-route-alias",
                            f"uses route decorator {node.attr!r} indirectly",
                        )
                    )
            elif isinstance(node, ast.ClassDef):
                protocol = module.protocol_bindings.get(node.name)
                if protocol in _HTTP_ROUTER_PROTOCOLS:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-router-provenance",
                            "HTTP router subclasses are not canonical APIRouter constructors",
                        )
                    )
                elif protocol in _HTTP_ROUTE_PROTOCOLS:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-route-construction",
                            "APIRoute subclasses must not bypass canonical router decorators",
                        )
                    )
                elif protocol in _HTTP_APP_PROTOCOLS:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-app-provenance",
                            "FastAPI subclasses are not canonical application constructors",
                        )
                    )
            elif (
                isinstance(
                    node,
                    (ast.Assign, ast.AnnAssign, ast.NamedExpr),
                )
                and not inside_http
            ):
                value = node.value
                resolved = (
                    _http_expression_name(value, module.bindings, module.constants)
                    if value is not None
                    else None
                )
                value_protocol = (
                    _http_value_protocol(
                        value,
                        module=module,
                        qualified_protocols=qualified_protocols,
                    )
                    if value is not None
                    else None
                )
                for name in sorted(
                    name
                    for target in _assignment_targets(node)
                    for name in _http_assignment_names(target)
                    if name == "router" or name.endswith("_router")
                ):
                    if value_protocol == _NON_HTTP_ROUTER_PROTOCOL:
                        continue
                    if not (
                        isinstance(value, ast.Call)
                        or bool(
                            resolved
                            and resolved.rsplit(".", maxsplit=1)[-1].endswith("router")
                        )
                    ):
                        continue
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-router-location",
                            f"exports router binding {name!r} outside transport/http",
                        )
                    )
            elif isinstance(node, ast.Call):
                if (
                    (inside_http or module.relative_path == policy.main_module)
                    and id(node) not in allowed_owner_argument_calls
                    and any(
                        _contains_proven_fastapi_endpoint_owner(
                            value,
                            module=module,
                        )
                        for value in (
                            *node.args,
                            *(keyword.value for keyword in node.keywords),
                        )
                    )
                ):
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-route-alias",
                            "passes a FastAPI app/router through indirect helper wiring",
                        )
                    )
                protocol = _http_expression_protocol(node.func, module=module)
                if protocol in {
                    _FASTAPI_APP_PROTOCOL,
                    _FASTAPI_ROUTER_PROTOCOL,
                } and _constructor_can_inject_routes(node, protocol=protocol):
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-route-construction",
                            "canonical constructors must not inject prebuilt routes",
                        )
                    )
                if protocol == _FASTAPI_ROUTER_PROTOCOL:
                    allowed_constructor = any(
                        constructor is node for constructor in constructors.values()
                    )
                    if not (inside_http and allowed_constructor):
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "http-router-location",
                                "APIRouter must be constructed once at module scope under transport/http",
                            )
                        )
                    if module.relative_path == policy.dependencies_module:
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "dependency-http-ownership",
                                "dependency module constructs APIRouter",
                            )
                        )
                elif protocol == _AMBIGUOUS_HTTP_ROUTER_PROTOCOL:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-router-provenance",
                            "APIRouter-like constructor is not proven to come from FastAPI",
                        )
                    )
                elif protocol in _HTTP_ROUTE_PROTOCOLS:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-route-construction",
                            "APIRoute objects must not bypass canonical router decorators",
                        )
                    )
                elif protocol == _FASTAPI_APP_PROTOCOL:
                    if id(node) not in allowed_fastapi_constructors:
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "http-app-location",
                                "FastAPI must be constructed only as the canonical app in main",
                            )
                        )
                elif protocol == _AMBIGUOUS_HTTP_APP_PROTOCOL:
                    violations.append(
                        ArchitectureViolation(
                            module.relative_path,
                            node.lineno,
                            "http-app-provenance",
                            "FastAPI-like constructor is not proven to come from FastAPI",
                        )
                    )
                elif not inside_http:
                    target = _http_expression_name(
                        node.func,
                        module.bindings,
                        module.constants,
                    )
                    terminal = target.rsplit(".", maxsplit=1)[-1] if target else ""
                    if terminal.startswith("create_") and terminal.endswith("_router"):
                        violations.append(
                            ArchitectureViolation(
                                module.relative_path,
                                node.lineno,
                                "http-router-location",
                                f"constructs router through {terminal!r} outside transport/http",
                            )
                        )

    if aggregator is not None:
        reachable = {aggregator.module}
        pending = [aggregator.module]
        while pending:
            current = pending.pop()
            for target in sorted(graph.get(current, ())):
                if target not in reachable:
                    reachable.add(target)
                    pending.append(target)
        definition_modules = {
            modules[definition.path].module
            for definition in definitions
            if definition.path in modules
            and _is_relative_to_directory(
                definition.path,
                policy.http_directory,
            )
        }
        for module_name in sorted(definition_modules - reachable):
            orphan = http_modules[module_name]
            violations.append(
                ArchitectureViolation(
                    orphan.relative_path,
                    1,
                    "http-endpoint-reachability",
                    "endpoint module is not included by the canonical aggregator",
                )
            )

    return tuple(sorted(set(violations)))


def _transaction_target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Starred):
        return _transaction_target_names(node.value)
    if isinstance(node, (ast.List, ast.Tuple)):
        return {
            name for element in node.elts for name in _transaction_target_names(element)
        }
    return set()


class _TransactionBindingCollector(ast.NodeVisitor):
    """Collect compile-time bindings without crossing a nested Python scope."""

    def __init__(self) -> None:
        self.local_names: set[str] = set()
        self.global_names: set[str] = set()
        self.nonlocal_names: set[str] = set()

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.local_names.add(node.id)

    def visit_Global(self, node: ast.Global) -> None:
        self.global_names.update(node.names)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        self.nonlocal_names.update(node.names)

    def visit_Import(self, node: ast.Import) -> None:
        for imported in node.names:
            self.local_names.add(
                imported.asname or imported.name.split(".", maxsplit=1)[0]
            )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for imported in node.names:
            if imported.name != "*":
                self.local_names.add(imported.asname or imported.name)

    def _visit_function_definition_expressions(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    ) -> None:
        for decorator in getattr(node, "decorator_list", ()):
            self.visit(decorator)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        returns = getattr(node, "returns", None)
        if returns is not None:
            self.visit(returns)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.local_names.add(node.name)
        self._visit_function_definition_expressions(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.local_names.add(node.name)
        self._visit_function_definition_expressions(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_function_definition_expressions(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.local_names.add(node.name)
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name is not None:
            self.local_names.add(node.name)
        for statement in node.body:
            self.visit(statement)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.pattern is not None:
            self.visit(node.pattern)
        if node.name is not None:
            self.local_names.add(node.name)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name is not None:
            self.local_names.add(node.name)

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        for key in node.keys:
            self.visit(key)
        for pattern in node.patterns:
            self.visit(pattern)
        if node.rest is not None:
            self.local_names.add(node.rest)

    def _visit_comprehension_expression(
        self,
        node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
    ) -> None:
        for generator in node.generators:
            self.visit(generator.iter)
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)

    visit_ListComp = _visit_comprehension_expression
    visit_SetComp = _visit_comprehension_expression
    visit_GeneratorExp = _visit_comprehension_expression
    visit_DictComp = _visit_comprehension_expression


def _transaction_scope_declarations(
    node: ast.Module
    | ast.FunctionDef
    | ast.AsyncFunctionDef
    | ast.Lambda
    | ast.ClassDef
    | ast.ListComp
    | ast.SetComp
    | ast.GeneratorExp
    | ast.DictComp,
) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    collector = _TransactionBindingCollector()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        collector.local_names.update(
            argument.arg
            for argument in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
            )
        )
        if node.args.vararg is not None:
            collector.local_names.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            collector.local_names.add(node.args.kwarg.arg)
        body = node.body if isinstance(node.body, list) else (node.body,)
        for child in body:
            collector.visit(child)
    elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
        for generator in node.generators:
            collector.local_names.update(_transaction_target_names(generator.target))
    else:
        for statement in node.body:
            collector.visit(statement)
    collector.local_names.difference_update(collector.global_names)
    collector.local_names.difference_update(collector.nonlocal_names)
    return (
        frozenset(collector.local_names),
        frozenset(collector.global_names),
        frozenset(collector.nonlocal_names),
    )


def _transaction_qualified_name(parent: str, child: str) -> str:
    return child if parent == "<module>" else f"{parent}.{child}"


_TRANSACTION_REFLECTION_NAMES = frozenset(
    {
        "__getattribute__",
        "getattr",
    }
)
_MAX_TRANSACTION_FACT_STRINGS = 32
_MAX_TRANSACTION_FACT_STRING_LENGTH = 128


@dataclass(frozen=True, slots=True)
class _LexicalTransactionFacts:
    strings: frozenset[str] = frozenset()
    receivers: frozenset[str] = frozenset()
    reflection: bool = False
    namespace: bool = False
    unknown: bool = False


def _merge_transaction_facts(
    *facts: _LexicalTransactionFacts,
) -> _LexicalTransactionFacts:
    strings = frozenset(value for fact in facts for value in fact.strings)
    receivers = frozenset(receiver for fact in facts for receiver in fact.receivers)
    return _LexicalTransactionFacts(
        strings=strings,
        receivers=receivers,
        reflection=any(fact.reflection for fact in facts),
        namespace=any(fact.namespace for fact in facts),
        unknown=any(fact.unknown for fact in facts),
    )


class _LexicalTransactionFactCollector(ast.NodeVisitor):
    """Collect bindings evaluated in one lexical Python scope."""

    def __init__(self) -> None:
        self.assignments: list[tuple[str, ast.AST]] = []
        self.imports: list[tuple[str, _LexicalTransactionFacts]] = []

    def _record_assignment(self, target: ast.AST, value: ast.AST) -> None:
        self.assignments.extend(
            (name, value) for name in _transaction_target_names(target)
        )

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._record_assignment(target, node.value)
        self.visit(node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self._record_assignment(node.target, node.value)
            self.visit(node.value)
        if node.annotation is not None:
            self.visit(node.annotation)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self._record_assignment(node.target, node.value)
        self.visit(node.value)

    def visit_For(self, node: ast.For) -> None:
        self._record_assignment(node.target, node.iter)
        self.generic_visit(node)

    visit_AsyncFor = visit_For

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            if item.optional_vars is not None:
                self._record_assignment(item.optional_vars, item.context_expr)
        self.generic_visit(node)

    visit_AsyncWith = visit_With

    def visit_Import(self, node: ast.Import) -> None:
        for imported in node.names:
            name = imported.asname or imported.name.split(".", maxsplit=1)[0]
            namespace = imported.name == "builtins"
            self.imports.append((name, _LexicalTransactionFacts(namespace=namespace)))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for imported in node.names:
            if imported.name == "*":
                continue
            name = imported.asname or imported.name
            self.imports.append(
                (
                    name,
                    _LexicalTransactionFacts(
                        reflection=(
                            node.module == "builtins" and imported.name == "getattr"
                        ),
                        namespace=(
                            node.module == "builtins"
                            and imported.name in {"type", "vars"}
                        ),
                    ),
                )
            )

    def _visit_function_definition_expressions(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    ) -> None:
        for decorator in getattr(node, "decorator_list", ()):
            self.visit(decorator)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        returns = getattr(node, "returns", None)
        if returns is not None:
            self.visit(returns)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_definition_expressions(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function_definition_expressions(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_function_definition_expressions(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)


_TRANSACTION_NAMESPACE_MARKERS = frozenset(
    {
        "__dict__",
        "__getattribute__",
        "__getitem__",
        "builtins",
        "get",
        "getattr",
        "type",
        "vars",
    }
)
_TRANSACTION_RECEIVER_REFLECTION_PARTS = frozenset(
    {
        "__call__",
        "__class__",
        "__dict__",
        "__func__",
        "__get__",
        "__getattribute__",
    }
)


@dataclass(slots=True)
class _LexicalTransactionScope:
    kind: str
    local_names: frozenset[str]
    global_names: frozenset[str]
    nonlocal_names: frozenset[str]
    parent: _LexicalTransactionScope | None
    facts: dict[str, _LexicalTransactionFacts]


class _LexicalTransactionBoundaryAnalyzer(ast.NodeVisitor):
    """Apply the deliberately small transaction direct-call grammar.

    This scanner does not execute or summarize Python.  A protected operation
    is inventory-safe only when its AST is a call whose callee is a protected
    attribute on a plain name/attribute receiver.  Every other statically
    visible protected reference or reflective access is rejected.
    """

    def __init__(
        self,
        *,
        path: str,
        methods: frozenset[str],
        receiver_names: frozenset[str] | None,
        tree: ast.Module,
    ) -> None:
        self.path = path
        self.methods = methods
        self.receiver_names = receiver_names
        self.boundaries: list[TransactionBoundary] = []
        self.indirect_violations: list[ArchitectureViolation] = []
        self._caller = "<module>"
        self._direct_callees = {
            id(node.func)
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in methods
            and self._plain_receiver_name(node.func.value) is not None
        }
        self._scopes = [self._build_scope(tree, kind="module", parent=None)]

    @staticmethod
    def _plain_receiver_name(node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return node.id
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "super"
            and not node.args
            and not node.keywords
        ):
            return "super"
        if isinstance(node, ast.Attribute):
            if node.attr in _TRANSACTION_RECEIVER_REFLECTION_PARTS:
                return None
            if (
                _LexicalTransactionBoundaryAnalyzer._plain_receiver_name(node.value)
                is None
            ):
                return None
            return node.attr
        return None

    @property
    def _scope(self) -> _LexicalTransactionScope:
        return self._scopes[-1]

    def _scope_parent_for_lookup(
        self,
        scope: _LexicalTransactionScope,
    ) -> _LexicalTransactionScope | None:
        parent = scope.parent
        if scope.kind in {"function", "comprehension"}:
            while parent is not None and parent.kind == "class":
                parent = parent.parent
        return parent

    def _resolve_name_facts(
        self,
        name: str,
        scope: _LexicalTransactionScope,
    ) -> _LexicalTransactionFacts:
        if name in scope.global_names:
            module = scope
            while module.parent is not None:
                module = module.parent
            if name in module.facts:
                return module.facts[name]
            return self._builtin_or_named_facts(name)
        if name in scope.nonlocal_names:
            parent = self._scope_parent_for_lookup(scope)
            while parent is not None and parent.kind != "module":
                if name in parent.local_names:
                    return parent.facts[name]
                parent = self._scope_parent_for_lookup(parent)
            return _LexicalTransactionFacts(unknown=True)
        if name in scope.local_names:
            return scope.facts[name]
        parent = self._scope_parent_for_lookup(scope)
        if parent is not None:
            return self._resolve_name_facts(name, parent)
        return self._builtin_or_named_facts(name)

    @staticmethod
    def _builtin_or_named_facts(name: str) -> _LexicalTransactionFacts:
        return _LexicalTransactionFacts(
            receivers=(
                frozenset()
                if name
                in {
                    "__builtins__",
                    "__import__",
                    "builtins",
                    "getattr",
                    "type",
                    "vars",
                }
                else frozenset({name})
            ),
            reflection=name == "getattr",
            namespace=name
            in {"__builtins__", "__import__", "builtins", "type", "vars"},
        )

    @staticmethod
    def _without_strings(
        facts: _LexicalTransactionFacts,
    ) -> _LexicalTransactionFacts:
        return _LexicalTransactionFacts(
            receivers=facts.receivers,
            reflection=facts.reflection,
            namespace=facts.namespace,
            unknown=facts.unknown,
        )

    def _expression_facts(
        self,
        node: ast.AST,
        *,
        scope: _LexicalTransactionScope | None = None,
        depth: int = 0,
    ) -> _LexicalTransactionFacts:
        active_scope = scope or self._scope
        if depth > 64:
            return _LexicalTransactionFacts(unknown=True)
        descend = {"scope": active_scope, "depth": depth + 1}
        if isinstance(node, ast.Name):
            return self._resolve_name_facts(node.id, active_scope)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, str) and len(node.value) <= (
                _MAX_TRANSACTION_FACT_STRING_LENGTH
            ):
                return _LexicalTransactionFacts(strings=frozenset({node.value}))
            return _LexicalTransactionFacts()
        if isinstance(node, (ast.Await, ast.Starred, ast.Yield, ast.YieldFrom)):
            value = getattr(node, "value", None)
            return (
                self._expression_facts(value, **descend)
                if value is not None
                else _LexicalTransactionFacts()
            )
        if isinstance(node, ast.NamedExpr):
            return self._expression_facts(node.value, **descend)
        if isinstance(node, ast.Attribute):
            base = self._expression_facts(node.value, **descend)
            receiver = self._plain_receiver_name(node)
            return _LexicalTransactionFacts(
                strings=base.strings,
                receivers=(
                    frozenset({receiver}) if receiver is not None else base.receivers
                ),
                reflection=(
                    base.reflection or node.attr in _TRANSACTION_REFLECTION_NAMES
                ),
                namespace=(
                    base.namespace or node.attr in _TRANSACTION_NAMESPACE_MARKERS
                ),
                unknown=base.unknown or receiver is None,
            )
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left = self._expression_facts(node.left, **descend)
            right = self._expression_facts(node.right, **descend)
            strings = {
                left_value + right_value
                for left_value in left.strings
                for right_value in right.strings
                if len(left_value + right_value) <= _MAX_TRANSACTION_FACT_STRING_LENGTH
            }
            ordered_strings = sorted(
                strings,
                key=lambda value: (value not in self.methods, value),
            )
            merged = _merge_transaction_facts(
                self._without_strings(left),
                self._without_strings(right),
            )
            return _LexicalTransactionFacts(
                strings=frozenset(ordered_strings[:_MAX_TRANSACTION_FACT_STRINGS]),
                receivers=merged.receivers,
                reflection=merged.reflection,
                namespace=merged.namespace,
                unknown=merged.unknown or not strings,
            )
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            return _merge_transaction_facts(
                *(self._expression_facts(element, **descend) for element in node.elts)
            )
        if isinstance(node, ast.Dict):
            return _merge_transaction_facts(
                *(
                    self._expression_facts(child, **descend)
                    for child in (*node.keys, *node.values)
                    if child is not None
                )
            )
        if isinstance(node, ast.IfExp):
            return _merge_transaction_facts(
                self._expression_facts(node.body, **descend),
                self._expression_facts(node.orelse, **descend),
            )
        if isinstance(node, ast.BoolOp):
            return _merge_transaction_facts(
                *(self._expression_facts(value, **descend) for value in node.values)
            )
        if isinstance(node, ast.Call):
            function = self._expression_facts(node.func, **descend)
            arguments = _merge_transaction_facts(
                *(
                    self._expression_facts(argument, **descend)
                    for argument in node.args
                ),
                *(
                    self._expression_facts(keyword.value, **descend)
                    for keyword in node.keywords
                ),
            )
            requested = arguments.strings
            known_dynamic = function.reflection or function.namespace
            return _LexicalTransactionFacts(
                strings=arguments.strings,
                receivers=arguments.receivers,
                reflection=(
                    known_dynamic and bool(requested & _TRANSACTION_REFLECTION_NAMES)
                ),
                namespace=(
                    function.namespace
                    or (
                        function.reflection
                        and (
                            arguments.namespace
                            or bool(requested & _TRANSACTION_NAMESPACE_MARKERS)
                        )
                    )
                ),
                unknown=arguments.unknown or not known_dynamic,
            )
        if isinstance(node, ast.Subscript):
            value = self._expression_facts(node.value, **descend)
            index = self._expression_facts(node.slice, **descend)
            merged = _merge_transaction_facts(value, index)
            return _LexicalTransactionFacts(
                strings=merged.strings,
                receivers=merged.receivers,
                reflection=(
                    value.reflection
                    or (
                        value.namespace
                        and bool(index.strings & _TRANSACTION_REFLECTION_NAMES)
                    )
                ),
                namespace=value.namespace,
                unknown=merged.unknown or not value.namespace,
            )
        if isinstance(
            node,
            (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
        ):
            return _LexicalTransactionFacts(unknown=True)
        children = tuple(ast.iter_child_nodes(node))
        merged = _merge_transaction_facts(
            *(self._expression_facts(child, **descend) for child in children)
        )
        return _LexicalTransactionFacts(
            strings=merged.strings,
            receivers=merged.receivers,
            reflection=merged.reflection,
            namespace=merged.namespace,
            unknown=True,
        )

    def _build_scope(
        self,
        node: ast.Module
        | ast.FunctionDef
        | ast.AsyncFunctionDef
        | ast.Lambda
        | ast.ClassDef
        | ast.ListComp
        | ast.SetComp
        | ast.GeneratorExp
        | ast.DictComp,
        *,
        kind: str,
        parent: _LexicalTransactionScope | None,
        defaults: tuple[tuple[str, ast.AST], ...] = (),
    ) -> _LexicalTransactionScope:
        declarations = _transaction_scope_declarations(node)
        facts = {
            name: _LexicalTransactionFacts(receivers=frozenset({name}))
            for name in declarations[0]
        }
        scope = _LexicalTransactionScope(kind, *declarations, parent, facts)
        collector = _LexicalTransactionFactCollector()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for statement in node.body:
                collector.visit(statement)
        elif isinstance(node, ast.Lambda):
            collector.visit(node.body)
        elif isinstance(
            node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)
        ):
            for generator in node.generators:
                collector.visit(generator.iter)
                for condition in generator.ifs:
                    collector.visit(condition)
            if isinstance(node, ast.DictComp):
                collector.visit(node.key)
                collector.visit(node.value)
            else:
                collector.visit(node.elt)
        else:
            for statement in node.body:
                collector.visit(statement)
        for name, imported in collector.imports:
            if name in scope.local_names:
                scope.facts[name] = _merge_transaction_facts(
                    scope.facts[name], imported
                )
        if parent is not None:
            for name, expression in defaults:
                if name in scope.local_names:
                    scope.facts[name] = _merge_transaction_facts(
                        scope.facts[name],
                        self._expression_facts(expression, scope=parent),
                    )
        assignments = tuple(
            (name, expression)
            for name, expression in collector.assignments
            if name in scope.local_names
        )
        for _iteration in range(len(assignments) + 1):
            changed = False
            for name, expression in assignments:
                merged = _merge_transaction_facts(
                    scope.facts[name],
                    self._expression_facts(expression, scope=scope),
                )
                if merged != scope.facts[name]:
                    scope.facts[name] = merged
                    changed = True
            if not changed:
                break
        return scope

    @staticmethod
    def _parameter_defaults(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    ) -> tuple[tuple[str, ast.AST], ...]:
        positional = (*node.args.posonlyargs, *node.args.args)
        defaults = list(
            zip(
                positional[len(positional) - len(node.args.defaults) :],
                node.args.defaults,
                strict=True,
            )
        )
        defaults.extend(
            (argument, default)
            for argument, default in zip(
                node.args.kwonlyargs,
                node.args.kw_defaults,
                strict=True,
            )
            if default is not None
        )
        return tuple((argument.arg, default) for argument, default in defaults)

    def _facts_are_selected(
        self,
        facts: _LexicalTransactionFacts,
        *,
        receiver: str | None = None,
    ) -> bool:
        if self.receiver_names is None:
            return True
        candidates = set(facts.receivers)
        if receiver is not None:
            candidates.add(receiver)
        return (
            facts.unknown
            or not candidates
            or not candidates.isdisjoint(self.receiver_names)
        )

    def _add_indirect(
        self,
        node: ast.AST,
        *,
        method: str | None = None,
        receiver: str | None = None,
        receiver_facts: _LexicalTransactionFacts | None = None,
    ) -> None:
        facts = receiver_facts or _LexicalTransactionFacts()
        if not self._facts_are_selected(facts, receiver=receiver):
            return
        message = (
            f"references transaction method {method!r} outside the direct-call grammar"
            if method is not None
            else "uses reflective transaction access outside the direct-call grammar"
        )
        self.indirect_violations.append(
            ArchitectureViolation(
                self.path,
                getattr(node, "lineno", 1),
                "transaction-indirect",
                message,
            )
        )

    def _protected_strings(self, node: ast.AST) -> frozenset[str]:
        return self._expression_facts(node).strings & self.methods

    def _visit_function_definition_expressions(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    ) -> None:
        for decorator in getattr(node, "decorator_list", ()):
            self.visit(decorator)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self.visit(node.args.vararg.annotation)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self.visit(node.args.kwarg.annotation)
        returns = getattr(node, "returns", None)
        if returns is not None:
            self.visit(returns)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)

    def _visit_function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        self._visit_function_definition_expressions(node)
        previous_caller = self._caller
        self._caller = _transaction_qualified_name(previous_caller, node.name)
        self._scopes.append(
            self._build_scope(
                node,
                kind="function",
                parent=self._scope,
                defaults=self._parameter_defaults(node),
            )
        )
        try:
            for statement in node.body:
                self.visit(statement)
        finally:
            self._scopes.pop()
            self._caller = previous_caller

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_function_definition_expressions(node)
        previous_caller = self._caller
        self._caller = _transaction_qualified_name(previous_caller, "<lambda>")
        self._scopes.append(
            self._build_scope(
                node,
                kind="function",
                parent=self._scope,
                defaults=self._parameter_defaults(node),
            )
        )
        try:
            self.visit(node.body)
        finally:
            self._scopes.pop()
            self._caller = previous_caller

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for type_parameter in getattr(node, "type_params", ()):
            self.visit(type_parameter)
        previous_caller = self._caller
        self._caller = _transaction_qualified_name(previous_caller, node.name)
        self._scopes.append(self._build_scope(node, kind="class", parent=self._scope))
        try:
            for statement in node.body:
                self.visit(statement)
        finally:
            self._scopes.pop()
            self._caller = previous_caller

    def visit_Call(self, node: ast.Call) -> None:
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in self.methods
            and id(node.func) in self._direct_callees
        ):
            receiver = self._plain_receiver_name(node.func.value)
            if self._facts_are_selected(
                self._expression_facts(node.func.value),
                receiver=receiver,
            ):
                self.boundaries.append(
                    TransactionBoundary(
                        path=self.path,
                        line=node.lineno,
                        column=node.col_offset,
                        caller=self._caller,
                        receiver=receiver,
                        method=node.func.attr,
                    )
                )
        else:
            protected = self._protected_strings(node)
            function = self._expression_facts(node.func)
            is_reflection = bool(protected) and (
                function.reflection or function.namespace
            )
            if is_reflection:
                method = next(iter(protected)) if len(protected) == 1 else None
                arguments = _merge_transaction_facts(
                    *(self._expression_facts(argument) for argument in node.args),
                    *(
                        self._expression_facts(keyword.value)
                        for keyword in node.keywords
                    ),
                )
                self._add_indirect(
                    node,
                    method=method,
                    receiver_facts=arguments,
                )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in self.methods and id(node) not in self._direct_callees:
            self._add_indirect(
                node,
                method=node.attr,
                receiver=self._plain_receiver_name(node.value),
                receiver_facts=self._expression_facts(node.value),
            )
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        protected = self._protected_strings(node.slice)
        value = self._expression_facts(node.value)
        if protected and value.namespace:
            method = next(iter(protected)) if len(protected) == 1 else None
            self._add_indirect(node, method=method, receiver_facts=value)
        self.generic_visit(node)


def _scan_transaction_boundaries(
    root: str | Path,
    *,
    methods: Sequence[str],
    receiver_names: Sequence[str] | None,
) -> tuple[
    tuple[TransactionBoundary, ...],
    tuple[ArchitectureViolation, ...],
    tuple[ArchitectureViolation, ...],
]:
    root_path = Path(root)
    method_names = frozenset(methods)
    scoped_receivers = frozenset(receiver_names) if receiver_names is not None else None
    boundaries: list[TransactionBoundary] = []
    indirect_violations: list[ArchitectureViolation] = []
    parse_violations: list[ArchitectureViolation] = []
    for path in _iter_python_files(root_path):
        relative = (
            Path(path.name) if root_path.is_file() else path.relative_to(root_path)
        )
        display_path = relative.as_posix()
        tree, found_parse_violations = _parse_file(path, display_path=display_path)
        parse_violations.extend(found_parse_violations)
        if tree is None:
            continue
        analyzer = _LexicalTransactionBoundaryAnalyzer(
            path=display_path,
            methods=method_names,
            receiver_names=scoped_receivers,
            tree=tree,
        )
        analyzer.visit(tree)
        boundaries.extend(analyzer.boundaries)
        indirect_violations.extend(analyzer.indirect_violations)
    return (
        tuple(sorted(boundaries)),
        tuple(sorted(set(indirect_violations))),
        tuple(sorted(set(parse_violations))),
    )


def find_transaction_boundaries(
    root: str | Path,
    *,
    methods: Sequence[str] = ("begin", "commit", "rollback"),
    receiver_names: Sequence[str] | None = None,
) -> tuple[TransactionBoundary, ...]:
    """Inventory every direct lexical transaction call in deterministic order.

    A direct call has the form ``receiver.method(...)`` with a plain name or
    dotted-attribute receiver, or ``super().method(...)``.  Reachability and
    generator suspension are intentionally irrelevant.  Unlike architecture
    violations, inventory entries retain their zero-based source column, so
    two calls on the same line remain distinct.  The default scans every
    receiver; ``receiver_names`` is a weaker legacy compatibility filter.
    """

    boundaries, _indirect_violations, _parse_violations = _scan_transaction_boundaries(
        root,
        methods=methods,
        receiver_names=receiver_names,
    )
    return boundaries


def find_transaction_boundary_violations(
    root: str | Path,
    *,
    allowed_relative_globs: Sequence[str],
    allowed_function_globs: Sequence[str] = (),
    methods: Sequence[str] = ("begin", "commit", "rollback"),
    receiver_names: Sequence[str] | None = None,
) -> tuple[ArchitectureViolation, ...]:
    """Find direct transactions outside owners and reject indirect access.

    ``allowed_relative_globs`` grants ownership to a whole module and should be
    reserved for dedicated UoW adapters. ``allowed_function_globs`` grants it
    to exact lexical callers using ``"relative/path.py:qualified.name"``
    patterns, so a leaf helper beside a command cannot inherit commit rights.

    Protected method references, aliases and reflective access outside the
    direct-call grammar produce ``transaction-indirect`` and cannot be
    allowlisted. Parse failures likewise always remain violations.

    ``receiver_names`` can scope legacy applications when an unrelated client
    legitimately exposes a direct method such as ``commit``. Unknown or
    structurally complex receivers remain selected so the filter cannot turn
    an indirect construct into a bypass. The default deliberately checks every
    receiver.
    """

    allowed = tuple(allowed_relative_globs)
    allowed_functions = tuple(allowed_function_globs)
    boundaries, indirect_violations, parse_violations = _scan_transaction_boundaries(
        root,
        methods=methods,
        receiver_names=receiver_names,
    )
    violations: list[ArchitectureViolation] = [
        *parse_violations,
        *indirect_violations,
    ]
    for boundary in boundaries:
        if any(PurePath(boundary.path).full_match(pattern) for pattern in allowed):
            continue
        caller = f"{boundary.path}:{boundary.caller}"
        if any(fnmatchcase(caller, pattern) for pattern in allowed_functions):
            continue
        violations.append(
            ArchitectureViolation(
                boundary.path,
                boundary.line,
                "transaction-boundary",
                f"calls transaction method {boundary.method!r} outside an allowed module",
            )
        )
    return tuple(sorted(set(violations)))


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
    "find_route_adapter_violations",
    "find_transaction_boundaries",
    "find_transaction_boundary_violations",
]
