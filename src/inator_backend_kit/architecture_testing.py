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
    """One exact, resolved transaction-method call in source code.

    ``column`` is the zero-based UTF-8 byte offset reported by :mod:`ast`.
    ``receiver`` is the resolved terminal receiver name when one is statically
    available.  Calls whose receiver is structurally unknown use ``None``.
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


@dataclass(frozen=True, slots=True)
class _UnknownTransactionValue:
    pass


@dataclass(frozen=True, slots=True)
class _ConstantTransactionValue:
    value: str | int


@dataclass(frozen=True, slots=True)
class _ReceiverTransactionValue:
    name: str


@dataclass(frozen=True, slots=True)
class _ResolvedTransactionValue:
    receiver: str | None
    method: str


@dataclass(frozen=True, slots=True)
class _BuiltinTransactionValue:
    name: str


@dataclass(frozen=True, slots=True)
class _TypeTransactionValue:
    receiver: str | None


@dataclass(frozen=True, slots=True)
class _TypeNamespaceTransactionValue:
    receiver: str | None


@dataclass(frozen=True, slots=True)
class _BoundGetattributeTransactionValue:
    receiver: str | None


@dataclass(frozen=True, slots=True)
class _NamespaceGetTransactionValue:
    namespace: str
    receiver: str | None = None


@dataclass(frozen=True, slots=True)
class _DescriptorGetTransactionValue:
    value: _ResolvedTransactionValue


@dataclass(frozen=True, slots=True)
class _CallableTransactionValue:
    token: int


@dataclass(frozen=True, slots=True)
class _PendingCallableTransactionValue:
    token: int
    arguments: tuple[frozenset[object], ...]
    keywords: tuple[tuple[str | None, frozenset[object]], ...]


@dataclass(frozen=True, slots=True)
class _GeneratorTransactionValue:
    token: int
    arguments: tuple[frozenset[object], ...] = ()
    keywords: tuple[tuple[str | None, frozenset[object]], ...] = ()


@dataclass(frozen=True, slots=True)
class _GeneratorMethodTransactionValue:
    generator: _GeneratorTransactionValue


@dataclass(frozen=True, slots=True)
class _SequenceTransactionValue:
    elements: tuple[frozenset[object], ...]


@dataclass(frozen=True, slots=True)
class _WidenedSequenceTransactionValue:
    elements: frozenset[object]


_UNKNOWN_TRANSACTION_VALUES = frozenset({_UnknownTransactionValue()})
_BUILTIN_TRANSACTION_MEMBERS = frozenset(
    {"anext", "getattr", "next", "object", "type", "vars"}
)
_MAX_TRANSACTION_SEQUENCE_DEPTH = 8


def _builtin_transaction_values(name: str) -> frozenset[object] | None:
    if name in {"builtins", "__builtins__"}:
        return frozenset({_BuiltinTransactionValue("module")})
    if name in _BUILTIN_TRANSACTION_MEMBERS:
        return frozenset({_BuiltinTransactionValue(name)})
    return None


def _flatten_transaction_sequence_values(
    values: Iterable[object],
) -> frozenset[object]:
    flattened: set[object] = set()
    pending = list(values)
    while pending:
        value = pending.pop()
        if isinstance(value, _SequenceTransactionValue):
            pending.extend(child for element in value.elements for child in element)
        elif isinstance(value, _WidenedSequenceTransactionValue):
            pending.extend(value.elements)
        else:
            flattened.add(value)
    flattened.update(_UNKNOWN_TRANSACTION_VALUES)
    return frozenset(flattened)


def _transaction_sequence_depth(value: object) -> int:
    if isinstance(value, _WidenedSequenceTransactionValue):
        return _MAX_TRANSACTION_SEQUENCE_DEPTH
    if not isinstance(value, _SequenceTransactionValue):
        return 0
    return 1 + max(
        (
            _transaction_sequence_depth(child)
            for element in value.elements
            for child in element
        ),
        default=0,
    )


def _transaction_sequence_value(
    elements: tuple[frozenset[object], ...],
) -> _SequenceTransactionValue | _WidenedSequenceTransactionValue:
    """Keep loop flow finite while retaining every transaction-capable leaf."""

    children = tuple(child for element in elements for child in element)
    if any(
        _transaction_sequence_depth(child) >= _MAX_TRANSACTION_SEQUENCE_DEPTH - 1
        for child in children
    ):
        return _WidenedSequenceTransactionValue(
            _flatten_transaction_sequence_values(children)
        )
    return _SequenceTransactionValue(elements)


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


@dataclass(slots=True)
class _TransactionScope:
    identity: int
    kind: str
    bindings: dict[str, frozenset[object]]
    local_names: frozenset[str]
    global_names: frozenset[str]
    nonlocal_names: frozenset[str]
    closure: _TransactionScope | None = None
    module: _TransactionScope | None = None

    def clone(self) -> _TransactionScope:
        memo: dict[int, _TransactionScope] = {}

        def clone_scope(scope: _TransactionScope) -> _TransactionScope:
            if id(scope) in memo:
                return memo[id(scope)]
            cloned = _TransactionScope(
                identity=scope.identity,
                kind=scope.kind,
                bindings=dict(scope.bindings),
                local_names=scope.local_names,
                global_names=scope.global_names,
                nonlocal_names=scope.nonlocal_names,
            )
            memo[id(scope)] = cloned
            cloned.closure = (
                clone_scope(scope.closure) if scope.closure is not None else None
            )
            cloned.module = (
                cloned if scope.kind == "module" else clone_scope(scope.module)
            )
            return cloned

        return clone_scope(self)

    def adopt(self, other: _TransactionScope) -> None:
        self.bindings = other.bindings
        self.closure = other.closure
        self.module = self if self.kind == "module" else other.module

    def _module_lookup(self, name: str) -> frozenset[object]:
        if name in self.bindings:
            return self.bindings[name]
        builtin = _builtin_transaction_values(name)
        if builtin is not None:
            return builtin
        return frozenset({_ReceiverTransactionValue(name)})

    def _find_nonlocal_owner(self, name: str) -> _TransactionScope | None:
        current = self.closure
        while current is not None and current.kind != "module":
            if current.kind in {"function", "comprehension"} and (
                name in current.local_names
            ):
                return current
            current = current.closure
        return None

    def lookup(self, name: str) -> frozenset[object]:
        if name in self.global_names:
            assert self.module is not None
            return self.module._module_lookup(name)
        if name in self.nonlocal_names:
            owner = self._find_nonlocal_owner(name)
            return (
                owner.lookup(name) if owner is not None else _UNKNOWN_TRANSACTION_VALUES
            )
        if self.kind in {"function", "comprehension"} and name in self.local_names:
            return self.bindings.get(name, _UNKNOWN_TRANSACTION_VALUES)
        if name in self.bindings:
            return self.bindings[name]
        if self.kind == "module":
            return self._module_lookup(name)
        if self.closure is not None:
            return self.closure.lookup(name)
        builtin = _builtin_transaction_values(name)
        return builtin or frozenset({_ReceiverTransactionValue(name)})

    def bind(self, name: str, values: frozenset[object]) -> None:
        if name in self.global_names:
            assert self.module is not None
            self.module.bindings[name] = values
            return
        if name in self.nonlocal_names:
            owner = self._find_nonlocal_owner(name)
            if owner is not None:
                owner.bindings[name] = values
                return
        if (
            self.kind == "comprehension"
            and name not in self.local_names
            and self.closure is not None
        ):
            self.closure.bind(name, values)
            return
        self.bindings[name] = values


def _merge_transaction_scopes(
    scopes: Sequence[_TransactionScope],
) -> _TransactionScope:
    if not scopes:
        raise ValueError("at least one transaction scope is required")
    first = scopes[0]
    merged_closure = (
        _merge_transaction_scopes(
            tuple(scope.closure for scope in scopes if scope.closure is not None)
        )
        if first.closure is not None
        else None
    )
    merged = _TransactionScope(
        identity=first.identity,
        kind=first.kind,
        bindings={},
        local_names=first.local_names,
        global_names=first.global_names,
        nonlocal_names=first.nonlocal_names,
        closure=merged_closure,
    )
    merged.module = merged if merged.kind == "module" else merged_closure.module
    names = set().union(*(scope.bindings for scope in scopes))
    for name in names:
        values: set[object] = set()
        for scope in scopes:
            if name in scope.bindings:
                values.update(scope.bindings[name])
            elif scope.kind in {"function", "comprehension"}:
                values.update(_UNKNOWN_TRANSACTION_VALUES)
            else:
                values.update(scope.lookup(name))
        merged.bindings[name] = frozenset(values)
    return merged


def _transaction_scopes_equal(
    left: _TransactionScope,
    right: _TransactionScope,
) -> bool:
    if (
        left.identity != right.identity
        or left.kind != right.kind
        or left.bindings != right.bindings
        or left.local_names != right.local_names
        or left.global_names != right.global_names
        or left.nonlocal_names != right.nonlocal_names
    ):
        return False
    if left.closure is None or right.closure is None:
        return left.closure is right.closure
    return _transaction_scopes_equal(left.closure, right.closure)


def _transaction_qualified_name(parent: str, child: str) -> str:
    return child if parent == "<module>" else f"{parent}.{child}"


def _transaction_lambdas_in_current_scope(node: ast.AST) -> tuple[ast.Lambda, ...]:
    """Return lambdas created by *node* without entering deferred bodies."""

    found: list[ast.Lambda] = []

    def visit_definition_expressions(
        definition: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
    ) -> None:
        for decorator in getattr(definition, "decorator_list", ()):
            visit(decorator)
        for argument in (
            *definition.args.posonlyargs,
            *definition.args.args,
            *definition.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                visit(argument.annotation)
        if (
            definition.args.vararg is not None
            and definition.args.vararg.annotation is not None
        ):
            visit(definition.args.vararg.annotation)
        if (
            definition.args.kwarg is not None
            and definition.args.kwarg.annotation is not None
        ):
            visit(definition.args.kwarg.annotation)
        for default in (
            *definition.args.defaults,
            *definition.args.kw_defaults,
        ):
            if default is not None:
                visit(default)
        returns = getattr(definition, "returns", None)
        if returns is not None:
            visit(returns)
        for type_parameter in getattr(definition, "type_params", ()):
            visit(type_parameter)

    def visit(current: ast.AST) -> None:
        if isinstance(current, ast.Lambda):
            visit_definition_expressions(current)
            found.append(current)
            return
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visit_definition_expressions(current)
            return
        if isinstance(current, ast.ClassDef):
            for decorator in current.decorator_list:
                visit(decorator)
            for base in current.bases:
                visit(base)
            for keyword in current.keywords:
                visit(keyword.value)
            for type_parameter in getattr(current, "type_params", ()):
                visit(type_parameter)
            return
        for child in ast.iter_child_nodes(current):
            visit(child)

    visit(node)
    return tuple(found)


def _transaction_function_is_generator(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
) -> bool:
    class YieldFinder(ast.NodeVisitor):
        found = False

        def visit_Yield(self, node: ast.Yield) -> None:
            self.found = True

        def visit_YieldFrom(self, node: ast.YieldFrom) -> None:
            self.found = True

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            return

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            return

        def visit_Lambda(self, node: ast.Lambda) -> None:
            return

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            return

    finder = YieldFinder()
    body = node.body if isinstance(node.body, list) else (node.body,)
    for child in body:
        finder.visit(child)
    return finder.found


@dataclass(frozen=True, slots=True)
class _TransactionCallableDefinition:
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
    owner_identity: int
    caller: str
    is_async: bool
    is_generator: bool


@dataclass(frozen=True, slots=True)
class _TransactionGeneratorDefinition:
    node: ast.GeneratorExp
    owner_identity: int
    caller: str
    first_iterable: frozenset[object]


@dataclass(slots=True)
class _TransactionFlow:
    normal: _TransactionScope | None
    breaks: list[_TransactionScope] = field(default_factory=list)
    continues: list[_TransactionScope] = field(default_factory=list)
    returns: list[tuple[_TransactionScope, frozenset[object]]] = field(
        default_factory=list
    )
    raises: list[_TransactionScope] = field(default_factory=list)

    def absorb(self, other: _TransactionFlow) -> None:
        self.breaks.extend(other.breaks)
        self.continues.extend(other.continues)
        self.returns.extend(other.returns)
        self.raises.extend(other.raises)


def _merge_optional_transaction_scopes(
    scopes: Iterable[_TransactionScope],
) -> _TransactionScope | None:
    available = tuple(scopes)
    return _merge_transaction_scopes(available) if available else None


class _TransactionBoundaryAnalyzer:
    def __init__(
        self,
        *,
        path: str,
        methods: frozenset[str],
        receiver_names: frozenset[str] | None,
    ) -> None:
        self.path = path
        self.methods = methods
        self.receiver_names = receiver_names
        self._max_transaction_string_length = max(
            map(
                len,
                (
                    *methods,
                    *_BUILTIN_TRANSACTION_MEMBERS,
                    "__getattribute__",
                ),
            )
        )
        self.boundaries: list[TransactionBoundary] = []
        self._seen_boundaries: set[tuple[int, str | None, str]] = set()
        self._callables: dict[int, _TransactionCallableDefinition] = {}
        self._generators: dict[int, _TransactionGeneratorDefinition] = {}
        self._active_callables: set[int] = set()
        self._exception_sinks: list[tuple[int, list[_TransactionScope]]] = []

    def analyze(self, tree: ast.Module) -> tuple[TransactionBoundary, ...]:
        local_names, global_names, nonlocal_names = _transaction_scope_declarations(
            tree
        )
        scope = _TransactionScope(
            identity=id(tree),
            kind="module",
            bindings={},
            local_names=local_names,
            global_names=global_names,
            nonlocal_names=nonlocal_names,
        )
        scope.module = scope
        self._analyze_statements(tree.body, scope, caller="<module>")
        return tuple(sorted(self.boundaries))

    def _capture_exception(self, scope: _TransactionScope) -> None:
        if self._exception_sinks:
            identity, states = self._exception_sinks[-1]
            captured = self._scope_with_identity(scope, identity)
            if captured is not None:
                states.append(captured.clone())

    @staticmethod
    def _scope_with_identity(
        scope: _TransactionScope,
        identity: int,
    ) -> _TransactionScope | None:
        current: _TransactionScope | None = scope
        while current is not None:
            if current.identity == identity:
                return current
            current = current.closure
        return None

    def _record_call(
        self,
        node: ast.expr,
        values: frozenset[object],
        *,
        caller: str,
    ) -> None:
        references = sorted(
            (value for value in values if isinstance(value, _ResolvedTransactionValue)),
            key=lambda value: (
                value.receiver is not None,
                value.receiver or "",
                value.method,
            ),
        )
        for reference in references:
            if (
                self.receiver_names is not None
                and reference.receiver not in self.receiver_names
            ):
                continue
            key = (id(node), reference.receiver, reference.method)
            if key in self._seen_boundaries:
                continue
            self._seen_boundaries.add(key)
            self.boundaries.append(
                TransactionBoundary(
                    path=self.path,
                    line=node.lineno,
                    column=node.col_offset,
                    caller=caller,
                    receiver=reference.receiver,
                    method=reference.method,
                )
            )

    @staticmethod
    def _receiver_names(
        node: ast.AST,
        values: frozenset[object],
    ) -> frozenset[str | None]:
        receivers: set[str | None] = {
            value.name
            for value in values
            if isinstance(value, _ReceiverTransactionValue)
        }
        receivers.update(
            value.receiver
            for value in values
            if isinstance(
                value, (_TypeTransactionValue, _TypeNamespaceTransactionValue)
            )
        )
        if receivers:
            return frozenset(receivers)
        if isinstance(node, ast.Name):
            return frozenset({node.id})
        if isinstance(node, ast.Attribute):
            return frozenset({node.attr})
        return frozenset({None})

    @staticmethod
    def _constant_strings(values: frozenset[object]) -> frozenset[str]:
        return frozenset(
            value.value
            for value in values
            if isinstance(value, _ConstantTransactionValue)
            and isinstance(value.value, str)
        )

    @staticmethod
    def _constant_integers(values: frozenset[object]) -> frozenset[int]:
        return frozenset(
            value.value
            for value in values
            if isinstance(value, _ConstantTransactionValue)
            and isinstance(value.value, int)
            and not isinstance(value.value, bool)
        )

    @staticmethod
    def _closure_parent(scope: _TransactionScope) -> _TransactionScope:
        current = scope
        while current.kind == "class" and current.closure is not None:
            current = current.closure
        return current

    def _new_function_scope(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        parent: _TransactionScope,
    ) -> _TransactionScope:
        closure = self._closure_parent(parent).clone()
        local_names, global_names, nonlocal_names = _transaction_scope_declarations(
            node
        )
        child = _TransactionScope(
            identity=id(node),
            kind="function",
            bindings={},
            local_names=local_names,
            global_names=global_names,
            nonlocal_names=nonlocal_names,
            closure=closure,
            module=closure.module,
        )
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            child.bind(
                argument.arg,
                frozenset({_ReceiverTransactionValue(argument.arg)}),
            )
        if node.args.vararg is not None:
            child.bind(
                node.args.vararg.arg,
                frozenset({_ReceiverTransactionValue(node.args.vararg.arg)}),
            )
        if node.args.kwarg is not None:
            child.bind(
                node.args.kwarg.arg,
                frozenset({_ReceiverTransactionValue(node.args.kwarg.arg)}),
            )
        return child

    def _eval_definition_expressions(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        for decorator in getattr(node, "decorator_list", ()):
            decorator_values = self._eval_expr(decorator, scope, caller=caller)
            self._record_call(decorator, decorator_values, caller=caller)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self._eval_expr(default, scope, caller=caller)
        for argument in (
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
        ):
            if argument.annotation is not None:
                self._eval_expr(argument.annotation, scope, caller=caller)
        if node.args.vararg is not None and node.args.vararg.annotation is not None:
            self._eval_expr(node.args.vararg.annotation, scope, caller=caller)
        if node.args.kwarg is not None and node.args.kwarg.annotation is not None:
            self._eval_expr(node.args.kwarg.annotation, scope, caller=caller)
        returns = getattr(node, "returns", None)
        if returns is not None:
            self._eval_expr(returns, scope, caller=caller)
        for type_parameter in getattr(node, "type_params", ()):
            self._eval_generic_node(type_parameter, scope, caller=caller)

    def _analyze_function_definition(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        self._eval_definition_expressions(node, scope, caller=caller)
        token = id(node)
        qualified_name = _transaction_qualified_name(caller, node.name)
        self._callables[token] = _TransactionCallableDefinition(
            node=node,
            owner_identity=scope.identity,
            caller=qualified_name,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            is_generator=_transaction_function_is_generator(node),
        )
        scope.bind(node.name, frozenset({_CallableTransactionValue(token)}))

    def _analyze_function_body(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        qualified_name = _transaction_qualified_name(caller, node.name)
        child = self._new_function_scope(node, scope)
        self._analyze_statements(node.body, child, caller=qualified_name)

    def _analyze_lambda_body(
        self,
        node: ast.Lambda,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        child = self._new_function_scope(node, scope)
        lambda_caller = _transaction_qualified_name(caller, "<lambda>")
        self._eval_expr(node.body, child, caller=lambda_caller)

    def _analyze_class_definition(
        self,
        node: ast.ClassDef,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        for decorator in node.decorator_list:
            decorator_values = self._eval_expr(decorator, scope, caller=caller)
            self._record_call(decorator, decorator_values, caller=caller)
        for base in node.bases:
            self._eval_expr(base, scope, caller=caller)
        for keyword in node.keywords:
            self._eval_expr(keyword.value, scope, caller=caller)
        for type_parameter in getattr(node, "type_params", ()):
            self._eval_generic_node(type_parameter, scope, caller=caller)
        self._analyze_class_body(node, scope, caller=caller, propagate=True)
        scope.bind(node.name, _UNKNOWN_TRANSACTION_VALUES)

    def _analyze_class_body(
        self,
        node: ast.ClassDef,
        scope: _TransactionScope,
        *,
        caller: str,
        propagate: bool = False,
    ) -> None:
        qualified_name = _transaction_qualified_name(caller, node.name)
        closure_source = self._closure_parent(scope)
        closure = closure_source if propagate else closure_source.clone()
        local_names, global_names, nonlocal_names = _transaction_scope_declarations(
            node
        )
        child = _TransactionScope(
            identity=id(node),
            kind="class",
            bindings={},
            local_names=local_names,
            global_names=global_names,
            nonlocal_names=nonlocal_names,
            closure=closure,
            module=closure.module,
        )
        self._analyze_statements(node.body, child, caller=qualified_name)
        if propagate and child.closure is not None:
            closure_source.adopt(child.closure)

    def _analyze_statements(
        self,
        statements: Sequence[ast.stmt],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> _TransactionFlow:
        history = [scope.clone()]
        deferred: list[
            tuple[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, int]
        ] = []
        deferred_lambdas: list[tuple[ast.Lambda, int]] = []
        result = _TransactionFlow(normal=scope)
        for statement in statements:
            if result.normal is None:
                break
            statement_flow = self._analyze_statement(
                statement,
                result.normal,
                caller=caller,
            )
            result.absorb(statement_flow)
            result.normal = statement_flow.normal
            if result.normal is None:
                break
            scope.adopt(result.normal)
            history.append(scope.clone())
            if isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                deferred.append((statement, len(history) - 1))
            deferred_lambdas.extend(
                (lambda_node, len(history) - 1)
                for lambda_node in _transaction_lambdas_in_current_scope(statement)
            )
        for definition, history_index in deferred:
            definition_scope = _merge_transaction_scopes(tuple(history[history_index:]))
            if isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _transaction_function_is_generator(definition):
                    continue
                self._analyze_function_body(
                    definition,
                    definition_scope,
                    caller=caller,
                )
            else:
                self._analyze_deferred_class_definitions(
                    definition,
                    definition_scope,
                    caller=caller,
                )
        for lambda_node, history_index in deferred_lambdas:
            if _transaction_function_is_generator(lambda_node):
                continue
            self._analyze_lambda_body(
                lambda_node,
                _merge_transaction_scopes(tuple(history[history_index:])),
                caller=caller,
            )
        return result

    def _analyze_deferred_class_definitions(
        self,
        node: ast.ClassDef,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        """Revisit class callables without replaying its executed body.

        A method can observe module or enclosing-function bindings established
        after its class statement.  The class body itself, including method
        decorators and defaults, ran at the class statement and must retain
        that definition-time state.
        """

        qualified_name = _transaction_qualified_name(caller, node.name)

        def analyze_nested(statement: ast.stmt) -> None:
            for lambda_node in _transaction_lambdas_in_current_scope(statement):
                self._analyze_lambda_body(
                    lambda_node,
                    scope,
                    caller=qualified_name,
                )
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if _transaction_function_is_generator(statement):
                    return
                self._analyze_function_body(
                    statement,
                    scope,
                    caller=qualified_name,
                )
                return
            if isinstance(statement, ast.ClassDef):
                self._analyze_deferred_class_definitions(
                    statement,
                    scope,
                    caller=qualified_name,
                )
                return
            for child in ast.iter_child_nodes(statement):
                if isinstance(child, ast.stmt):
                    analyze_nested(child)

        for statement in node.body:
            analyze_nested(statement)

    def _analyze_statement(
        self,
        node: ast.stmt,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> _TransactionFlow:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self._analyze_function_definition(node, scope, caller=caller)
            return _TransactionFlow(scope)
        if isinstance(node, ast.ClassDef):
            self._analyze_class_definition(node, scope, caller=caller)
            return _TransactionFlow(scope)
        if isinstance(node, ast.Assign):
            values = self._eval_expr(node.value, scope, caller=caller)
            for target in node.targets:
                self._bind_target(target, values, scope, caller=caller)
            return _TransactionFlow(scope)
        if isinstance(node, ast.AnnAssign):
            self._eval_expr(node.annotation, scope, caller=caller)
            if node.value is not None:
                values = self._eval_expr(node.value, scope, caller=caller)
                self._bind_target(node.target, values, scope, caller=caller)
            return _TransactionFlow(scope)
        if isinstance(node, ast.TypeAlias):
            self._eval_expr(node.value, scope, caller=caller)
            for type_parameter in node.type_params:
                self._eval_generic_node(type_parameter, scope, caller=caller)
            self._bind_target(
                node.name,
                _UNKNOWN_TRANSACTION_VALUES,
                scope,
                caller=caller,
            )
            return _TransactionFlow(scope)
        if isinstance(node, ast.AugAssign):
            self._eval_expr(node.target, scope, caller=caller)
            self._eval_expr(node.value, scope, caller=caller)
            self._bind_target(
                node.target, _UNKNOWN_TRANSACTION_VALUES, scope, caller=caller
            )
            return _TransactionFlow(scope)
        if isinstance(node, ast.Expr):
            self._eval_expr(node.value, scope, caller=caller)
            return _TransactionFlow(scope)
        if isinstance(node, ast.Return):
            values = (
                self._eval_expr(node.value, scope, caller=caller)
                if node.value is not None
                else _UNKNOWN_TRANSACTION_VALUES
            )
            return _TransactionFlow(None, returns=[(scope.clone(), values)])
        if isinstance(node, ast.Raise):
            if node.exc is not None:
                self._eval_expr(node.exc, scope, caller=caller)
            if node.cause is not None:
                self._eval_expr(node.cause, scope, caller=caller)
            return _TransactionFlow(None, raises=[scope.clone()])
        if isinstance(node, ast.Assert):
            self._eval_expr(node.test, scope, caller=caller)
            if node.msg is not None:
                self._eval_expr(node.msg, scope, caller=caller)
            return _TransactionFlow(scope, raises=[scope.clone()])
        if isinstance(node, ast.If):
            self._eval_expr(node.test, scope, caller=caller)
            body_flow = self._analyze_statements(
                node.body,
                scope.clone(),
                caller=caller,
            )
            else_flow = self._analyze_statements(
                node.orelse,
                scope.clone(),
                caller=caller,
            )
            normal = _merge_optional_transaction_scopes(
                candidate
                for candidate in (body_flow.normal, else_flow.normal)
                if candidate is not None
            )
            result = _TransactionFlow(normal)
            result.absorb(body_flow)
            result.absorb(else_flow)
            if normal is not None:
                scope.adopt(normal)
                result.normal = scope
            return result
        if isinstance(node, (ast.For, ast.AsyncFor)):
            iterable = self._eval_expr(node.iter, scope, caller=caller)
            entry_scope = scope.clone()
            loop_scope = entry_scope.clone()
            loop_exits = _TransactionFlow(None)
            # Scope merging is monotone over the finite, sequence-widened value
            # domain, so convergence has no arbitrary iteration ceiling.
            while True:
                body_scope = loop_scope.clone()
                self._resume_generators(iterable, body_scope, caller=caller)
                self._bind_target(
                    node.target,
                    self._iterable_values(iterable),
                    body_scope,
                    caller=caller,
                )
                body_flow = self._analyze_statements(
                    node.body,
                    body_scope,
                    caller=caller,
                )
                loop_exits.absorb(body_flow)
                feedback = [entry_scope]
                if body_flow.normal is not None:
                    feedback.append(body_flow.normal)
                feedback.extend(body_flow.continues)
                merged = _merge_transaction_scopes(tuple(feedback))
                if _transaction_scopes_equal(loop_scope, merged):
                    loop_scope = merged
                    break
                loop_scope = merged
            else_flow = self._analyze_statements(
                node.orelse,
                loop_scope.clone(),
                caller=caller,
            )
            normal = _merge_optional_transaction_scopes(
                candidate
                for candidate in (*loop_exits.breaks, else_flow.normal)
                if candidate is not None
            )
            result = _TransactionFlow(normal)
            result.returns.extend(loop_exits.returns)
            result.raises.extend(loop_exits.raises)
            result.absorb(else_flow)
            result.breaks = list(else_flow.breaks)
            result.continues = list(else_flow.continues)
            if normal is not None:
                scope.adopt(normal)
                result.normal = scope
            return result
        if isinstance(node, ast.While):
            entry_scope = scope.clone()
            loop_scope = entry_scope.clone()
            loop_exits = _TransactionFlow(None)
            # See the corresponding ``for`` worklist above.
            while True:
                body_scope = loop_scope.clone()
                self._eval_expr(node.test, body_scope, caller=caller)
                body_flow = self._analyze_statements(
                    node.body,
                    body_scope,
                    caller=caller,
                )
                loop_exits.absorb(body_flow)
                feedback = [entry_scope]
                if body_flow.normal is not None:
                    feedback.append(body_flow.normal)
                feedback.extend(body_flow.continues)
                merged = _merge_transaction_scopes(tuple(feedback))
                if _transaction_scopes_equal(loop_scope, merged):
                    loop_scope = merged
                    break
                loop_scope = merged
            exhausted = loop_scope.clone()
            self._eval_expr(node.test, exhausted, caller=caller)
            else_flow = self._analyze_statements(
                node.orelse,
                exhausted,
                caller=caller,
            )
            normal = _merge_optional_transaction_scopes(
                candidate
                for candidate in (*loop_exits.breaks, else_flow.normal)
                if candidate is not None
            )
            result = _TransactionFlow(normal)
            result.returns.extend(loop_exits.returns)
            result.raises.extend(loop_exits.raises)
            result.absorb(else_flow)
            result.breaks = list(else_flow.breaks)
            result.continues = list(else_flow.continues)
            if normal is not None:
                scope.adopt(normal)
                result.normal = scope
            return result
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self._eval_expr(item.context_expr, scope, caller=caller)
                if item.optional_vars is not None:
                    self._bind_target(
                        item.optional_vars,
                        _UNKNOWN_TRANSACTION_VALUES,
                        scope,
                        caller=caller,
                    )
            return self._analyze_statements(node.body, scope, caller=caller)
        if isinstance(node, (ast.Try, ast.TryStar)):
            exception_states = [scope.clone()]
            self._exception_sinks.append((scope.identity, exception_states))
            body_flow = self._analyze_statements(
                node.body,
                scope.clone(),
                caller=caller,
            )
            self._exception_sinks.pop()

            success_flow = (
                self._analyze_statements(
                    node.orelse,
                    body_flow.normal,
                    caller=caller,
                )
                if body_flow.normal is not None
                else _TransactionFlow(None)
            )
            handler_sources = (*exception_states, *body_flow.raises)
            handler_entry = _merge_transaction_scopes(handler_sources)
            handler_flows: list[_TransactionFlow] = []
            for handler in node.handlers:
                branch = handler_entry.clone()
                if handler.type is not None:
                    self._eval_expr(handler.type, branch, caller=caller)
                if handler.name is not None:
                    branch.bind(handler.name, _UNKNOWN_TRANSACTION_VALUES)
                handler_flows.append(
                    self._analyze_statements(
                        handler.body,
                        branch,
                        caller=caller,
                    )
                )

            normal = _merge_optional_transaction_scopes(
                candidate
                for candidate in (
                    success_flow.normal,
                    *(flow.normal for flow in handler_flows),
                )
                if candidate is not None
            )
            combined = _TransactionFlow(normal)
            combined.breaks.extend(body_flow.breaks)
            combined.continues.extend(body_flow.continues)
            combined.returns.extend(body_flow.returns)
            combined.absorb(success_flow)
            if not node.handlers:
                combined.raises.extend(body_flow.raises)
                combined.raises.extend(exception_states)
            for handler_flow in handler_flows:
                combined.absorb(handler_flow)
            combined = self._apply_finally(
                combined,
                node.finalbody,
                caller=caller,
            )
            if combined.normal is not None:
                scope.adopt(combined.normal)
                combined.normal = scope
            return combined
        if isinstance(node, ast.Match):
            self._eval_expr(node.subject, scope, caller=caller)
            remaining: _TransactionScope | None = scope.clone()
            result = _TransactionFlow(None)
            normal_branches: list[_TransactionScope] = []
            for case in node.cases:
                if remaining is None:
                    break
                pattern_entry = remaining.clone()
                branch = remaining.clone()
                for name in _transaction_pattern_names(case.pattern):
                    branch.bind(name, _UNKNOWN_TRANSACTION_VALUES)
                if case.guard is not None:
                    self._eval_expr(case.guard, branch, caller=caller)
                    remaining = branch.clone()
                    if not _transaction_pattern_is_irrefutable(case.pattern):
                        remaining = _merge_transaction_scopes(
                            (pattern_entry, remaining)
                        )
                elif _transaction_pattern_is_irrefutable(case.pattern):
                    remaining = None
                else:
                    remaining = pattern_entry
                case_flow = self._analyze_statements(
                    case.body,
                    branch,
                    caller=caller,
                )
                result.absorb(case_flow)
                if case_flow.normal is not None:
                    normal_branches.append(case_flow.normal)
            if remaining is not None:
                normal_branches.append(remaining)
            normal = _merge_optional_transaction_scopes(normal_branches)
            if normal is not None:
                scope.adopt(normal)
                result.normal = scope
            return result
        if isinstance(node, ast.Delete):
            for target in node.targets:
                for name in _transaction_target_names(target):
                    scope.bind(name, _UNKNOWN_TRANSACTION_VALUES)
            return _TransactionFlow(scope)
        if isinstance(node, ast.Import):
            for imported in node.names:
                name = imported.asname or imported.name.split(".", maxsplit=1)[0]
                values = (
                    frozenset({_BuiltinTransactionValue("module")})
                    if imported.name == "builtins"
                    else _UNKNOWN_TRANSACTION_VALUES
                )
                scope.bind(name, values)
            return _TransactionFlow(scope)
        if isinstance(node, ast.ImportFrom):
            for imported in node.names:
                if imported.name == "*":
                    continue
                name = imported.asname or imported.name
                values = (
                    frozenset({_BuiltinTransactionValue(imported.name)})
                    if node.module == "builtins"
                    and imported.name in _BUILTIN_TRANSACTION_MEMBERS
                    else _UNKNOWN_TRANSACTION_VALUES
                )
                scope.bind(name, values)
            return _TransactionFlow(scope)
        if isinstance(node, ast.Break):
            return _TransactionFlow(None, breaks=[scope.clone()])
        if isinstance(node, ast.Continue):
            return _TransactionFlow(None, continues=[scope.clone()])
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Pass)):
            return _TransactionFlow(scope)
        self._eval_generic_node(node, scope, caller=caller)
        return _TransactionFlow(scope)

    def _apply_finally(
        self,
        flow: _TransactionFlow,
        statements: Sequence[ast.stmt],
        *,
        caller: str,
    ) -> _TransactionFlow:
        if not statements:
            return flow
        entrants: list[tuple[str, _TransactionScope, frozenset[object] | None]] = []
        if flow.normal is not None:
            entrants.append(("normal", flow.normal, None))
        entrants.extend(("break", state, None) for state in flow.breaks)
        entrants.extend(("continue", state, None) for state in flow.continues)
        entrants.extend(("return", state, values) for state, values in flow.returns)
        entrants.extend(("raise", state, None) for state in flow.raises)
        if not entrants:
            return flow

        entry = _merge_transaction_scopes(
            tuple(state for _kind, state, _values in entrants)
        )
        final_flow = self._analyze_statements(statements, entry, caller=caller)
        result = _TransactionFlow(None)
        if final_flow.normal is not None:
            for kind, _state, values in entrants:
                resumed = final_flow.normal.clone()
                if kind == "normal":
                    result.normal = (
                        resumed
                        if result.normal is None
                        else _merge_transaction_scopes((result.normal, resumed))
                    )
                elif kind == "break":
                    result.breaks.append(resumed)
                elif kind == "continue":
                    result.continues.append(resumed)
                elif kind == "return":
                    assert values is not None
                    result.returns.append((resumed, values))
                else:
                    result.raises.append(resumed)
        result.absorb(final_flow)
        return result

    def _eval_generic_node(
        self,
        node: ast.AST,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.expr):
                self._eval_expr(child, scope, caller=caller)
            elif isinstance(child, ast.stmt):
                self._analyze_statement(child, scope, caller=caller)
            else:
                self._eval_generic_node(child, scope, caller=caller)

    def _eval_expr(
        self,
        node: ast.expr,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> frozenset[object]:
        if isinstance(node, ast.Name):
            return scope.lookup(node.id)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (str, int)):
                return frozenset({_ConstantTransactionValue(node.value)})
            return _UNKNOWN_TRANSACTION_VALUES
        if isinstance(node, ast.NamedExpr):
            values = self._eval_expr(node.value, scope, caller=caller)
            self._bind_target(node.target, values, scope, caller=caller)
            return values
        if isinstance(node, ast.Attribute):
            owner_values = self._eval_expr(node.value, scope, caller=caller)
            self._capture_exception(scope)
            result: set[object] = set()
            if node.attr in self.methods:
                result.update(
                    _ResolvedTransactionValue(receiver, node.attr)
                    for receiver in self._receiver_names(node.value, owner_values)
                )
            if node.attr == "__call__":
                result.update(owner_values)
                return frozenset(result)
            if node.attr == "__class__":
                result.update(
                    _TypeTransactionValue(receiver)
                    for receiver in self._receiver_names(node.value, owner_values)
                )
                return frozenset(result)
            for value in owner_values:
                if isinstance(value, _GeneratorTransactionValue) and node.attr in {
                    "__anext__",
                    "__next__",
                }:
                    result.add(_GeneratorMethodTransactionValue(value))
                if (
                    isinstance(value, _BuiltinTransactionValue)
                    and value.name == "module"
                ):
                    if node.attr in _BUILTIN_TRANSACTION_MEMBERS:
                        result.add(_BuiltinTransactionValue(node.attr))
                    elif node.attr == "__dict__":
                        result.add(_BuiltinTransactionValue("namespace"))
                if (
                    isinstance(value, _BuiltinTransactionValue)
                    and value.name == "namespace"
                    and node.attr == "get"
                ):
                    result.add(_NamespaceGetTransactionValue("builtins"))
                if (
                    isinstance(value, _BuiltinTransactionValue)
                    and value.name == "object"
                ):
                    if node.attr == "__getattribute__":
                        result.add(_BuiltinTransactionValue("object.__getattribute__"))
                if isinstance(value, _TypeTransactionValue) and node.attr == "__dict__":
                    result.add(_TypeNamespaceTransactionValue(value.receiver))
                if (
                    isinstance(value, _TypeNamespaceTransactionValue)
                    and node.attr == "get"
                ):
                    result.add(_NamespaceGetTransactionValue("type", value.receiver))
                if isinstance(value, _ResolvedTransactionValue):
                    if node.attr == "__get__":
                        result.add(_DescriptorGetTransactionValue(value))
                    elif node.attr == "__func__":
                        result.add(value)
            if node.attr == "__getattribute__":
                result.update(
                    _BoundGetattributeTransactionValue(receiver)
                    for receiver in self._receiver_names(node.value, owner_values)
                )
            if not result:
                result.add(_ReceiverTransactionValue(node.attr))
            return frozenset(result)
        if isinstance(node, ast.Subscript):
            owner_values = self._eval_expr(node.value, scope, caller=caller)
            slice_values = self._eval_expr(node.slice, scope, caller=caller)
            self._capture_exception(scope)
            result: set[object] = set()
            strings = self._constant_strings(slice_values)
            integers = self._constant_integers(slice_values)
            for value in owner_values:
                if isinstance(value, _SequenceTransactionValue):
                    for index in integers:
                        if -len(value.elements) <= index < len(value.elements):
                            result.update(value.elements[index])
                elif isinstance(value, _WidenedSequenceTransactionValue):
                    result.update(value.elements)
                elif isinstance(value, _TypeNamespaceTransactionValue):
                    result.update(
                        _ResolvedTransactionValue(value.receiver, method)
                        for method in strings
                        if method in self.methods
                    )
                elif isinstance(value, _BuiltinTransactionValue) and value.name in {
                    "module",
                    "namespace",
                }:
                    result.update(
                        _BuiltinTransactionValue(name)
                        for name in strings
                        if name in _BUILTIN_TRANSACTION_MEMBERS
                    )
            return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES
        if isinstance(node, ast.Call):
            function_values = self._eval_expr(node.func, scope, caller=caller)
            argument_values = [
                self._eval_expr(argument, scope, caller=caller)
                for argument in node.args
            ]
            keyword_values = [
                (keyword.arg, self._eval_expr(keyword.value, scope, caller=caller))
                for keyword in node.keywords
            ]
            self._capture_exception(scope)
            self._record_call(node, function_values, caller=caller)
            return self._call_result(
                node,
                function_values,
                argument_values,
                keyword_values,
                scope,
                caller=caller,
            )
        if isinstance(node, ast.BinOp):
            left = self._eval_expr(node.left, scope, caller=caller)
            right = self._eval_expr(node.right, scope, caller=caller)
            if isinstance(node.op, ast.Add):
                strings = {
                    _ConstantTransactionValue(left_value + right_value)
                    for left_value in self._constant_strings(left)
                    for right_value in self._constant_strings(right)
                    if len(left_value + right_value)
                    <= self._max_transaction_string_length
                }
                if strings:
                    if any(
                        not isinstance(value, _ConstantTransactionValue)
                        for value in (*left, *right)
                    ):
                        strings.update(_UNKNOWN_TRANSACTION_VALUES)
                    return frozenset(strings)
            return _UNKNOWN_TRANSACTION_VALUES
        if isinstance(node, (ast.Tuple, ast.List)):
            elements = tuple(
                self._eval_expr(element, scope, caller=caller) for element in node.elts
            )
            return frozenset({_transaction_sequence_value(elements)})
        if isinstance(node, ast.GeneratorExp):
            first_iterable = self._eval_expr(
                node.generators[0].iter,
                scope,
                caller=caller,
            )
            token = id(node)
            self._generators[token] = _TransactionGeneratorDefinition(
                node=node,
                owner_identity=scope.identity,
                caller=caller,
                first_iterable=first_iterable,
            )
            return frozenset({_GeneratorTransactionValue(token)})
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp)):
            self._eval_comprehension(node, scope, caller=caller)
            return _UNKNOWN_TRANSACTION_VALUES
        if isinstance(node, ast.Lambda):
            self._eval_definition_expressions(node, scope, caller=caller)
            token = id(node)
            lambda_caller = _transaction_qualified_name(caller, "<lambda>")
            self._callables[token] = _TransactionCallableDefinition(
                node=node,
                owner_identity=scope.identity,
                caller=lambda_caller,
                is_async=False,
                is_generator=_transaction_function_is_generator(node),
            )
            return frozenset({_CallableTransactionValue(token)})
        if isinstance(node, ast.IfExp):
            self._eval_expr(node.test, scope, caller=caller)
            body_scope = scope.clone()
            else_scope = scope.clone()
            body_values = self._eval_expr(node.body, body_scope, caller=caller)
            else_values = self._eval_expr(node.orelse, else_scope, caller=caller)
            scope.adopt(_merge_transaction_scopes((body_scope, else_scope)))
            return frozenset((*body_values, *else_values))
        if isinstance(node, ast.BoolOp):
            continuation = scope.clone()
            possible_scopes: list[_TransactionScope] = []
            result: set[object] = set()
            for value in node.values:
                result.update(self._eval_expr(value, continuation, caller=caller))
                possible_scopes.append(continuation.clone())
            scope.adopt(_merge_transaction_scopes(tuple(possible_scopes)))
            return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES
        if isinstance(node, ast.Await):
            values = self._eval_expr(node.value, scope, caller=caller)
            return self._resume_pending_callables(values, scope, caller=caller)
        if isinstance(node, (ast.Yield, ast.YieldFrom, ast.Starred)):
            value = node.value
            return (
                self._eval_expr(value, scope, caller=caller)
                if value is not None
                else _UNKNOWN_TRANSACTION_VALUES
            )
        self._eval_generic_node(node, scope, caller=caller)
        return _UNKNOWN_TRANSACTION_VALUES

    def _call_result(
        self,
        node: ast.Call,
        function_values: frozenset[object],
        argument_values: Sequence[frozenset[object]],
        keyword_values: Sequence[tuple[str | None, frozenset[object]]],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> frozenset[object]:
        result: set[object] = set()
        for function in function_values:
            if isinstance(function, _CallableTransactionValue):
                definition = self._callables.get(function.token)
                if definition is None:
                    continue
                if definition.is_generator:
                    result.add(
                        _GeneratorTransactionValue(
                            function.token,
                            tuple(argument_values),
                            tuple(keyword_values),
                        )
                    )
                elif definition.is_async:
                    result.add(
                        _PendingCallableTransactionValue(
                            function.token,
                            tuple(argument_values),
                            tuple(keyword_values),
                        )
                    )
                else:
                    result.update(
                        self._invoke_callable(
                            function.token,
                            argument_values,
                            keyword_values,
                            scope,
                            caller=caller,
                        )
                    )
                continue
            if isinstance(function, _GeneratorMethodTransactionValue):
                self._resume_generator_value(
                    function.generator,
                    scope,
                    caller=caller,
                )
                continue
            if isinstance(function, _DescriptorGetTransactionValue):
                result.add(function.value)
                continue
            if isinstance(function, _NamespaceGetTransactionValue):
                if not argument_values:
                    continue
                names = self._constant_strings(argument_values[0])
                if function.namespace == "type":
                    result.update(
                        _ResolvedTransactionValue(function.receiver, name)
                        for name in names
                        if name in self.methods
                    )
                else:
                    result.update(
                        _BuiltinTransactionValue(name)
                        for name in names
                        if name in _BUILTIN_TRANSACTION_MEMBERS
                    )
                continue
            if not isinstance(function, _BuiltinTransactionValue):
                if isinstance(function, _BoundGetattributeTransactionValue) and (
                    argument_values
                ):
                    result.update(
                        _ResolvedTransactionValue(function.receiver, method)
                        for method in self._constant_strings(argument_values[0])
                        if method in self.methods
                    )
                continue
            if function.name == "type" and argument_values:
                result.update(
                    _TypeTransactionValue(receiver)
                    for receiver in self._receiver_names(
                        node.args[0], argument_values[0]
                    )
                )
            elif function.name == "vars" and argument_values:
                result.update(
                    _TypeNamespaceTransactionValue(value.receiver)
                    for value in argument_values[0]
                    if isinstance(value, _TypeTransactionValue)
                )
                if any(
                    isinstance(value, _BuiltinTransactionValue)
                    and value.name == "module"
                    for value in argument_values[0]
                ):
                    result.add(_BuiltinTransactionValue("namespace"))
            elif function.name in {"anext", "next"} and argument_values:
                self._resume_generators(argument_values[0], scope, caller=caller)
            elif (
                function.name in {"getattr", "object.__getattribute__"}
                and len(argument_values) >= 2
            ):
                result.update(
                    self._reflective_attribute_values(
                        node.args[0],
                        argument_values[0],
                        argument_values[1],
                    )
                )
        return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES

    def _invoke_callable(
        self,
        token: int,
        argument_values: Sequence[frozenset[object]],
        keyword_values: Sequence[tuple[str | None, frozenset[object]]],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> frozenset[object]:
        definition = self._callables.get(token)
        if definition is None or token in self._active_callables:
            return _UNKNOWN_TRANSACTION_VALUES
        owner = self._scope_with_identity(scope, definition.owner_identity)
        if owner is None:
            return _UNKNOWN_TRANSACTION_VALUES

        self._active_callables.add(token)
        callable_exceptions: list[_TransactionScope] = []
        self._exception_sinks.append((definition.owner_identity, callable_exceptions))
        try:
            child = self._new_function_scope(definition.node, owner)
            self._bind_callable_arguments(
                definition.node,
                child,
                argument_values,
                keyword_values,
            )
            if isinstance(definition.node, ast.Lambda):
                returned = self._eval_expr(
                    definition.node.body,
                    child,
                    caller=definition.caller,
                )
                flow = _TransactionFlow(
                    None,
                    returns=[(child, returned)],
                )
            else:
                flow = self._analyze_statements(
                    definition.node.body,
                    child,
                    caller=definition.caller,
                )
        finally:
            self._exception_sinks.pop()
            self._active_callables.remove(token)

        completed = [
            state
            for state in (
                flow.normal,
                *(state for state, _values in flow.returns),
            )
            if state is not None
        ]
        owner_states = [
            found
            for state in completed
            if (found := self._scope_with_identity(state, definition.owner_identity))
            is not None
        ]
        if owner_states:
            owner.adopt(_merge_transaction_scopes(tuple(owner_states)))

        if self._exception_sinks:
            for raised in (*callable_exceptions, *flow.raises):
                raised_owner = self._scope_with_identity(
                    raised,
                    definition.owner_identity,
                )
                if raised_owner is None:
                    continue
                exception_scope = scope.clone()
                exception_owner = self._scope_with_identity(
                    exception_scope,
                    definition.owner_identity,
                )
                if exception_owner is not None:
                    exception_owner.adopt(raised_owner)
                    self._exception_sinks[-1][1].append(exception_scope)

        result: set[object] = {
            value for _state, values in flow.returns for value in values
        }
        if flow.normal is not None:
            result.update(_UNKNOWN_TRANSACTION_VALUES)
        return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES

    @staticmethod
    def _bind_callable_arguments(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        scope: _TransactionScope,
        argument_values: Sequence[frozenset[object]],
        keyword_values: Sequence[tuple[str | None, frozenset[object]]],
    ) -> None:
        positional = (*node.args.posonlyargs, *node.args.args)
        for argument, values in zip(positional, argument_values, strict=False):
            scope.bind(argument.arg, values)
        by_name = {
            argument.arg: argument
            for argument in (*node.args.args, *node.args.kwonlyargs)
        }
        for name, values in keyword_values:
            if name is not None and name in by_name:
                scope.bind(name, values)

    def _resume_pending_callables(
        self,
        values: frozenset[object],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> frozenset[object]:
        result: set[object] = set()
        resumed = False
        for value in values:
            if not isinstance(value, _PendingCallableTransactionValue):
                result.add(value)
                continue
            resumed = True
            result.update(
                self._invoke_callable(
                    value.token,
                    value.arguments,
                    value.keywords,
                    scope,
                    caller=caller,
                )
            )
        if not result and resumed:
            return _UNKNOWN_TRANSACTION_VALUES
        return frozenset(result) if result else values

    def _resume_generators(
        self,
        values: frozenset[object],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        for value in values:
            if isinstance(value, _GeneratorTransactionValue):
                self._resume_generator_value(value, scope, caller=caller)

    def _resume_generator_value(
        self,
        value: _GeneratorTransactionValue,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        if value.token in self._callables:
            self._invoke_callable(
                value.token,
                value.arguments,
                value.keywords,
                scope,
                caller=caller,
            )
            return
        self._resume_generator(value.token, scope, caller=caller)

    def _resume_generator(
        self,
        token: int,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        definition = self._generators.get(token)
        if definition is None:
            return
        owner = self._scope_with_identity(scope, definition.owner_identity)
        if owner is None:
            return
        node = definition.node
        local_names, global_names, nonlocal_names = _transaction_scope_declarations(
            node
        )
        entry_scope = owner.clone()
        iteration_scope = owner.clone()
        closure = self._closure_parent(iteration_scope)
        child = _TransactionScope(
            identity=id(node),
            kind="comprehension",
            bindings={},
            local_names=local_names,
            global_names=global_names,
            nonlocal_names=nonlocal_names,
            closure=closure,
            module=closure.module,
        )
        first_generator = node.generators[0]
        self._bind_target(
            first_generator.target,
            self._iterable_values(definition.first_iterable),
            child,
            caller=definition.caller,
        )
        for condition in first_generator.ifs:
            self._eval_expr(condition, child, caller=definition.caller)
        for generator in node.generators[1:]:
            iterable = self._eval_expr(
                generator.iter,
                child,
                caller=definition.caller,
            )
            self._bind_target(
                generator.target,
                self._iterable_values(iterable),
                child,
                caller=definition.caller,
            )
            for condition in generator.ifs:
                self._eval_expr(condition, child, caller=definition.caller)
        self._eval_expr(node.elt, child, caller=definition.caller)
        if child.closure is not None and child.closure.identity == owner.identity:
            owner.adopt(_merge_transaction_scopes((entry_scope, child.closure)))

    def _reflective_attribute_values(
        self,
        owner_node: ast.expr,
        owner_values: frozenset[object],
        attribute_values: frozenset[object],
    ) -> frozenset[object]:
        result: set[object] = set()
        names = self._constant_strings(attribute_values)
        for name in names:
            if name in self.methods:
                result.update(
                    _ResolvedTransactionValue(receiver, name)
                    for receiver in self._receiver_names(owner_node, owner_values)
                )
            if name == "__call__":
                result.update(
                    value
                    for value in owner_values
                    if isinstance(value, _ResolvedTransactionValue)
                )
            if name == "__getattribute__":
                result.update(
                    _BoundGetattributeTransactionValue(receiver)
                    for receiver in self._receiver_names(owner_node, owner_values)
                )
            for value in owner_values:
                if (
                    isinstance(value, _BuiltinTransactionValue)
                    and value.name == "module"
                ):
                    if name in _BUILTIN_TRANSACTION_MEMBERS:
                        result.add(_BuiltinTransactionValue(name))
                elif isinstance(value, _TypeTransactionValue) and name == "__dict__":
                    result.add(_TypeNamespaceTransactionValue(value.receiver))
        return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES

    def _bind_target(
        self,
        target: ast.expr,
        values: frozenset[object],
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        if isinstance(target, ast.Name):
            scope.bind(target.id, values)
            return
        if isinstance(target, ast.Starred):
            self._bind_target(target.value, values, scope, caller=caller)
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            sequences = tuple(
                value
                for value in values
                if isinstance(value, _SequenceTransactionValue)
            )
            widened = tuple(
                value
                for value in values
                if isinstance(value, _WidenedSequenceTransactionValue)
            )
            starred_indexes = [
                index
                for index, element in enumerate(target.elts)
                if isinstance(element, ast.Starred)
            ]
            for index, child in enumerate(target.elts):
                child_values: set[object] = set()
                for sequence in widened:
                    child_values.update(sequence.elements)
                for sequence in sequences:
                    if not starred_indexes and len(sequence.elements) == len(
                        target.elts
                    ):
                        child_values.update(sequence.elements[index])
                    elif (
                        len(starred_indexes) == 1
                        and len(sequence.elements) >= len(target.elts) - 1
                    ):
                        star = starred_indexes[0]
                        if index < star:
                            child_values.update(sequence.elements[index])
                        elif index > star:
                            offset = len(sequence.elements) - len(target.elts) + index
                            child_values.update(sequence.elements[offset])
                        else:
                            stop = len(sequence.elements) - (
                                len(target.elts) - star - 1
                            )
                            child_values.add(
                                _transaction_sequence_value(
                                    sequence.elements[star:stop]
                                )
                            )
                if len(sequences) + len(widened) != len(values) or not child_values:
                    child_values.update(_UNKNOWN_TRANSACTION_VALUES)
                self._bind_target(
                    child,
                    frozenset(child_values),
                    scope,
                    caller=caller,
                )
            return
        if isinstance(target, ast.Attribute):
            self._eval_expr(target.value, scope, caller=caller)
        elif isinstance(target, ast.Subscript):
            self._eval_expr(target.value, scope, caller=caller)
            self._eval_expr(target.slice, scope, caller=caller)

    @staticmethod
    def _iterable_values(values: frozenset[object]) -> frozenset[object]:
        result: set[object] = set()
        for value in values:
            if isinstance(value, _SequenceTransactionValue):
                for element in value.elements:
                    result.update(element)
            elif isinstance(value, _WidenedSequenceTransactionValue):
                result.update(value.elements)
        return frozenset(result) if result else _UNKNOWN_TRANSACTION_VALUES

    def _eval_comprehension(
        self,
        node: ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp,
        scope: _TransactionScope,
        *,
        caller: str,
    ) -> None:
        local_names, global_names, nonlocal_names = _transaction_scope_declarations(
            node
        )
        first_generator = node.generators[0]
        first_iterable = self._eval_expr(first_generator.iter, scope, caller=caller)
        entry_scope = scope.clone()
        iteration_scope = scope.clone()
        closure = self._closure_parent(iteration_scope)
        child = _TransactionScope(
            identity=id(node),
            kind="comprehension",
            bindings={},
            local_names=local_names,
            global_names=global_names,
            nonlocal_names=nonlocal_names,
            closure=closure,
            module=closure.module,
        )
        self._bind_target(
            first_generator.target,
            self._iterable_values(first_iterable),
            child,
            caller=caller,
        )
        for condition in first_generator.ifs:
            self._eval_expr(condition, child, caller=caller)
        for generator in node.generators[1:]:
            iterable = self._eval_expr(generator.iter, child, caller=caller)
            self._bind_target(
                generator.target,
                self._iterable_values(iterable),
                child,
                caller=caller,
            )
            for condition in generator.ifs:
                self._eval_expr(condition, child, caller=caller)
        if isinstance(node, ast.DictComp):
            self._eval_expr(node.key, child, caller=caller)
            self._eval_expr(node.value, child, caller=caller)
        else:
            self._eval_expr(node.elt, child, caller=caller)
        if closure is iteration_scope and child.closure is not None:
            scope.adopt(_merge_transaction_scopes((entry_scope, child.closure)))


def _transaction_pattern_names(pattern: ast.pattern) -> frozenset[str]:
    names: set[str] = set()
    for node in ast.walk(pattern):
        if isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            names.add(node.rest)
    return frozenset(names)


def _transaction_pattern_is_irrefutable(pattern: ast.pattern) -> bool:
    if isinstance(pattern, ast.MatchAs):
        return pattern.pattern is None or _transaction_pattern_is_irrefutable(
            pattern.pattern
        )
    if isinstance(pattern, ast.MatchOr):
        return any(
            _transaction_pattern_is_irrefutable(child) for child in pattern.patterns
        )
    return False


def _scan_transaction_boundaries(
    root: str | Path,
    *,
    methods: Sequence[str],
    receiver_names: Sequence[str] | None,
) -> tuple[tuple[TransactionBoundary, ...], tuple[ArchitectureViolation, ...]]:
    root_path = Path(root)
    method_names = frozenset(methods)
    scoped_receivers = frozenset(receiver_names) if receiver_names is not None else None
    boundaries: list[TransactionBoundary] = []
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
        boundaries.extend(
            _TransactionBoundaryAnalyzer(
                path=display_path,
                methods=method_names,
                receiver_names=scoped_receivers,
            ).analyze(tree)
        )
    return tuple(sorted(boundaries)), tuple(sorted(set(parse_violations)))


def find_transaction_boundaries(
    root: str | Path,
    *,
    methods: Sequence[str] = ("begin", "commit", "rollback"),
    receiver_names: Sequence[str] | None = None,
) -> tuple[TransactionBoundary, ...]:
    """Inventory every exact resolved transaction call in deterministic order.

    Unlike architecture violations, inventory entries retain their zero-based
    source column, so two calls on the same line remain distinct.  The default
    scans every receiver; ``receiver_names`` is intended only for legacy code
    where unrelated clients expose transaction-like method names.
    """

    boundaries, _parse_violations = _scan_transaction_boundaries(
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
    """Find transaction methods outside explicit top-level/UoW owners.

    ``allowed_relative_globs`` grants ownership to a whole module and should be
    reserved for dedicated UoW adapters. ``allowed_function_globs`` grants it
    to exact lexical callers using ``"relative/path.py:qualified.name"``
    patterns, so a leaf helper beside a command cannot inherit commit rights.

    ``receiver_names`` can scope legacy applications to known session/UoW
    variable names when another domain client legitimately exposes a method
    such as ``commit``.  The default is deliberately conservative and checks
    every receiver.
    """

    allowed = tuple(allowed_relative_globs)
    allowed_functions = tuple(allowed_function_globs)
    boundaries, parse_violations = _scan_transaction_boundaries(
        root,
        methods=methods,
        receiver_names=receiver_names,
    )
    violations: list[ArchitectureViolation] = []
    for violation in parse_violations:
        if any(PurePath(violation.path).full_match(pattern) for pattern in allowed):
            continue
        violations.append(violation)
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
