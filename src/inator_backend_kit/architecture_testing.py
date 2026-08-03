"""Reusable AST ratchets for application/transport architecture boundaries.

The helpers in this module are deliberately static and dependency-free.  They
are intended for tests and release gates: an application chooses its own
module prefixes and allowlists, then freezes the desired dependency direction.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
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


_LEXICAL_SCOPE_NODES = (
    ast.Module,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.Lambda,
    ast.ClassDef,
)


def _nodes_by_lexical_scope(tree: ast.Module) -> dict[ast.AST, tuple[ast.AST, ...]]:
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    scopes: dict[ast.AST, list[ast.AST]] = {
        node: [] for node in ast.walk(tree) if isinstance(node, _LEXICAL_SCOPE_NODES)
    }
    for node in ast.walk(tree):
        current = node
        while current not in scopes:
            current = parents[current]
        scopes[current].append(node)
    return {scope: tuple(nodes) for scope, nodes in scopes.items()}


def _lexical_scope_parents(
    tree: ast.Module,
    scopes: Iterable[ast.AST],
) -> dict[ast.AST, ast.AST | None]:
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    scope_set = frozenset(scopes)
    result: dict[ast.AST, ast.AST | None] = {}
    for scope in scope_set:
        current = parents.get(scope)
        while current is not None and current not in scope_set:
            current = parents.get(current)
        result[scope] = current
    return result


def _scope_local_names(scope: ast.AST, nodes: Sequence[ast.AST]) -> set[str]:
    names = {
        node.id
        for node in nodes
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        names.update(
            argument.arg
            for argument in (
                *scope.args.posonlyargs,
                *scope.args.args,
                *scope.args.kwonlyargs,
            )
        )
        if scope.args.vararg is not None:
            names.add(scope.args.vararg.arg)
        if scope.args.kwarg is not None:
            names.add(scope.args.kwarg.arg)
    for node in nodes:
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            names.difference_update(node.names)
    return names


def _assignment_targets(node: ast.Assign | ast.AnnAssign) -> tuple[ast.expr, ...]:
    return tuple(node.targets) if isinstance(node, ast.Assign) else (node.target,)


def _assignment_value_pairs(
    target: ast.expr,
    value: ast.expr,
) -> tuple[tuple[ast.Name, ast.expr], ...]:
    if isinstance(target, ast.Name):
        return ((target, value),)
    if (
        isinstance(target, (ast.List, ast.Tuple))
        and isinstance(value, (ast.List, ast.Tuple))
        and len(target.elts) == len(value.elts)
    ):
        return tuple(
            pair
            for child_target, child_value in zip(target.elts, value.elts, strict=True)
            for pair in _assignment_value_pairs(child_target, child_value)
        )
    return ()


def _assignment_pairs(
    node: ast.Assign | ast.AnnAssign,
) -> tuple[tuple[ast.Name, ast.expr], ...]:
    if node.value is None:
        return ()
    return tuple(
        pair
        for target in _assignment_targets(node)
        for pair in _assignment_value_pairs(target, node.value)
    )


def _transaction_receiver_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _transaction_reference(
    node: ast.AST,
    *,
    aliases: dict[str, tuple[str | None, str]],
    constants: dict[str, str],
    getattr_aliases: set[str],
    builtins_aliases: set[str],
    method_names: frozenset[str],
) -> tuple[str | None, str] | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id)
    if isinstance(node, ast.Attribute) and node.attr in method_names:
        return _transaction_receiver_name(node.value), node.attr

    if isinstance(node, ast.Subscript):
        method = _constant_string(node.slice, constants)
        container = node.value
        type_call: ast.Call | None = None
        if (
            isinstance(container, ast.Call)
            and len(container.args) == 1
            and (
                isinstance(container.func, ast.Name)
                and container.func.id == "vars"
                or isinstance(container.func, ast.Attribute)
                and isinstance(container.func.value, ast.Name)
                and container.func.value.id in builtins_aliases
                and container.func.attr == "vars"
            )
            and isinstance(container.args[0], ast.Call)
        ):
            type_call = container.args[0]
        elif (
            isinstance(container, ast.Attribute)
            and container.attr == "__dict__"
            and isinstance(container.value, ast.Call)
        ):
            type_call = container.value
        if (
            method in method_names
            and type_call is not None
            and len(type_call.args) == 1
            and (
                isinstance(type_call.func, ast.Name)
                and type_call.func.id == "type"
                or isinstance(type_call.func, ast.Attribute)
                and isinstance(type_call.func.value, ast.Name)
                and type_call.func.value.id in builtins_aliases
                and type_call.func.attr == "type"
            )
        ):
            return _transaction_receiver_name(type_call.args[0]), method

    if not isinstance(node, ast.Call):
        return None
    if (
        isinstance(node.func, ast.Attribute)
        and node.func.attr == "__getattribute__"
        and node.args
    ):
        method = _constant_string(node.args[0], constants)
        if method in method_names:
            return _transaction_receiver_name(node.func.value), method
    if len(node.args) < 2:
        return None
    is_getattr = (
        isinstance(node.func, ast.Name)
        and node.func.id in getattr_aliases
        or isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in builtins_aliases
        and node.func.attr == "getattr"
    )
    if not is_getattr:
        return None
    method = _constant_string(node.args[1], constants)
    if method not in method_names:
        return None
    return _transaction_receiver_name(node.args[0]), method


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

    root_path = Path(root)
    allowed = tuple(allowed_relative_globs)
    allowed_functions = tuple(allowed_function_globs)
    method_names = frozenset(methods)
    scoped_receivers = frozenset(receiver_names) if receiver_names is not None else None
    violations: list[ArchitectureViolation] = []
    for path in _iter_python_files(root_path):
        relative = (
            Path(path.name) if root_path.is_file() else path.relative_to(root_path)
        )
        if any(
            PurePath(relative.as_posix()).full_match(pattern) for pattern in allowed
        ):
            continue
        display_path = relative.as_posix()
        tree, parse_violations = _parse_file(path, display_path=display_path)
        violations.extend(parse_violations)
        if tree is None:
            continue
        nodes_by_scope = _nodes_by_lexical_scope(tree)
        scope_parents = _lexical_scope_parents(tree, nodes_by_scope)

        def scope_qualified_name(scope: ast.AST) -> str:
            names: list[str] = []
            current: ast.AST | None = scope
            while current is not None:
                if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    names.append(current.name)
                elif isinstance(current, ast.Lambda):
                    names.append("<lambda>")
                elif isinstance(current, ast.ClassDef):
                    names.append(current.name)
                current = scope_parents[current]
            return ".".join(reversed(names)) or "<module>"

        def scope_depth(scope: ast.AST) -> int:
            depth = 0
            while (scope := scope_parents[scope]) is not None:
                depth += 1
            return depth

        constants_by_scope: dict[ast.AST, dict[str, str]] = {}
        aliases_by_scope: dict[ast.AST, dict[str, tuple[str | None, str]]] = {}
        getattr_aliases_by_scope: dict[ast.AST, set[str]] = {}
        builtins_aliases_by_scope: dict[ast.AST, set[str]] = {}
        for scope in sorted(nodes_by_scope, key=scope_depth):
            scope_nodes = nodes_by_scope[scope]
            parent_scope = scope_parents[scope]
            constants = (
                dict(constants_by_scope[parent_scope])
                if parent_scope is not None
                else {}
            )
            aliases = (
                dict(aliases_by_scope[parent_scope]) if parent_scope is not None else {}
            )
            getattr_aliases = (
                set(getattr_aliases_by_scope[parent_scope])
                if parent_scope is not None
                else {"getattr"}
            )
            builtins_aliases = (
                set(builtins_aliases_by_scope[parent_scope])
                if parent_scope is not None
                else {"builtins", "__builtins__"}
            )
            for local_name in _scope_local_names(scope, scope_nodes):
                constants.pop(local_name, None)
                aliases.pop(local_name, None)
                if local_name != "getattr":
                    getattr_aliases.discard(local_name)

            for import_node in scope_nodes:
                if isinstance(import_node, ast.Import):
                    for imported in import_node.names:
                        if imported.name == "builtins":
                            builtins_aliases.add(imported.asname or imported.name)
                elif (
                    isinstance(import_node, ast.ImportFrom)
                    and import_node.module == "builtins"
                ):
                    for imported in import_node.names:
                        if imported.name == "getattr":
                            getattr_aliases.add(imported.asname or imported.name)

            assignments = tuple(
                node
                for node in scope_nodes
                if isinstance(node, (ast.Assign, ast.AnnAssign))
                and node.value is not None
            )
            for _iteration in range(len(assignments) + 1):
                changed = False
                for assignment in assignments:
                    for target, source in _assignment_pairs(assignment):
                        constant = _constant_string(source, constants)
                        if (
                            constant is not None
                            and constants.get(target.id) != constant
                        ):
                            constants[target.id] = constant
                            changed = True
                if not changed:
                    break

            for _iteration in range(len(assignments) + 1):
                changed = False
                for assignment in assignments:
                    for target, source in _assignment_pairs(assignment):
                        is_getattr_alias = (
                            isinstance(source, ast.Name)
                            and source.id in getattr_aliases
                            or isinstance(source, ast.Attribute)
                            and isinstance(source.value, ast.Name)
                            and source.value.id in builtins_aliases
                            and source.attr == "getattr"
                        )
                        if is_getattr_alias and target.id not in getattr_aliases:
                            getattr_aliases.add(target.id)
                            changed = True
                if not changed:
                    break

            for _iteration in range(len(assignments) + 1):
                changed = False
                for assignment in assignments:
                    for target, source in _assignment_pairs(assignment):
                        reference = _transaction_reference(
                            source,
                            aliases=aliases,
                            constants=constants,
                            getattr_aliases=getattr_aliases,
                            builtins_aliases=builtins_aliases,
                            method_names=method_names,
                        )
                        if (
                            reference is not None
                            and aliases.get(target.id) != reference
                        ):
                            aliases[target.id] = reference
                            changed = True
                if not changed:
                    break

            constants_by_scope[scope] = constants
            aliases_by_scope[scope] = aliases
            getattr_aliases_by_scope[scope] = getattr_aliases
            builtins_aliases_by_scope[scope] = builtins_aliases

            for node in scope_nodes:
                if not isinstance(node, ast.Call):
                    continue
                reference = _transaction_reference(
                    node.func,
                    aliases=aliases,
                    constants=constants,
                    getattr_aliases=getattr_aliases,
                    builtins_aliases=builtins_aliases,
                    method_names=method_names,
                )
                if reference is None:
                    continue
                receiver_name, method = reference
                if (
                    scoped_receivers is not None
                    and receiver_name not in scoped_receivers
                ):
                    continue
                caller = f"{display_path}:{scope_qualified_name(scope)}"
                if any(fnmatchcase(caller, pattern) for pattern in allowed_functions):
                    continue
                violations.append(
                    ArchitectureViolation(
                        display_path,
                        node.lineno,
                        "transaction-boundary",
                        f"calls transaction method {method!r} outside an allowed module",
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
    "assert_no_architecture_violations",
    "find_import_boundary_violations",
    "find_import_cycle_violations",
    "find_route_adapter_violations",
    "find_transaction_boundary_violations",
]
