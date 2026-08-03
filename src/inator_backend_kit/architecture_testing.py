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


_ROUTE_METHODS = frozenset({"delete", "get", "head", "options", "patch", "post", "put"})
_REFLECTIVE_IMPORT_ROOTS = frozenset({"builtins", "importlib"})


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


def _validate_module_prefix(value: str, *, field_name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_name} must be a non-empty module name")
    if any(not part.isidentifier() for part in value.split(".")):
        raise ValueError(f"{field_name} must be a dotted Python module name")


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
    "ImportBoundaryPolicy",
    "ImportCyclePolicy",
    "RouteAdapterPolicy",
    "TransactionBoundary",
    "assert_no_architecture_violations",
    "find_import_boundary_violations",
    "find_import_cycle_violations",
    "find_route_adapter_violations",
    "find_transaction_boundaries",
    "find_transaction_boundary_violations",
]
