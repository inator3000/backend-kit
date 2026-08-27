"""Source loading and endpoint inventory for HTTP architecture scans."""

from __future__ import annotations

import ast
from pathlib import Path, PurePath

from ._architecture_http_types import (
    _HttpSourceModule,
    _http_candidate_owner_names,
    _http_constants,
    _http_expression_protocol,
    _http_final_top_level_assignments,
    _http_import_bindings,
    _http_route_decorator_owner_names,
    _http_router_candidate_names,
    _http_shadowed_name_ids,
    _http_unresolved_binding_names,
    _is_relative_to_directory,
    _non_http_router_names,
    _populate_http_protocol_lineage,
    _simple_assignment_name,
)
from .architecture_testing import (
    ArchitectureViolation,
    HttpCompositionPolicy,
    HttpEndpointDefinition,
    _FASTAPI_APP_INSTANCE_PROTOCOL,
    _FASTAPI_APP_PROTOCOL,
    _FASTAPI_ROUTER_INSTANCE_PROTOCOL,
    _FASTAPI_ROUTER_PROTOCOL,
    _HTTP_SCAN_MAX_AST_NODES,
    _HTTP_SCAN_MAX_MODULES,
    _NON_HTTP_ROUTER_PROTOCOL,
    _ROUTE_METHODS,
    _iter_python_files,
    _matches_prefix,
    _module_bindings,
    _module_name,
    _parse_file,
    _resolve_import_from,
)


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
