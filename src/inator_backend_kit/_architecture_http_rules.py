"""Composition-only policy rules for HTTP architecture scans."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from pathlib import PurePath

from ._architecture_http_inventory import (
    _contains_proven_fastapi_endpoint_owner,
    _legacy_route_module,
)
from ._architecture_http_types import (
    _HttpSourceModule,
    _assignment_targets,
    _http_constant_string,
    _http_expression_name,
    _http_expression_protocol,
)
from .architecture_testing import (
    ArchitectureViolation,
    HttpEndpointDefinition,
    _HTTP_APP_PROTOCOLS,
    _HTTP_ROUTER_PROTOCOLS,
    _HTTP_ROUTE_PROTOCOLS,
    _NON_HTTP_ROUTER_PROTOCOL,
    _ROUTE_METHODS,
    _ROUTE_MUTATION_METHODS,
    _ROUTE_REFLECTION_NAMES,
    _matches_prefix,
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
