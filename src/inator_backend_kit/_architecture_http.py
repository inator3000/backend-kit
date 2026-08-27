"""Recursive static FastAPI composition analysis.

The stable public API remains in :mod:`inator_backend_kit.architecture_testing`.
This focused facade composes the private source, inventory and policy modules.
"""

from __future__ import annotations

import ast
from pathlib import Path, PurePath

from ._architecture_http_inventory import (
    _constructor_can_inject_routes,
    _contains_proven_fastapi_endpoint_owner,
    _dependency_facade_path,
    _direct_route_decorators,
    _exports_non_http_router,
    _http_endpoint_definitions_from_module,
    _is_fastapi_call,
    _is_legacy_route_import,
    _legacy_route_path,
    _load_http_source_modules,
    _looks_like_router_owner,
    _router_constructor_assignments,
)
from ._architecture_http_rules import (
    _dynamic_http_facade_violations,
    _http_module_relative_path,
    _included_http_module,
    _is_safe_composition_value,
    _reflective_route_wiring_violations,
    _router_export_violations,
    _top_level_call_ids,
)
from ._architecture_http_types import (
    _assignment_targets,
    _http_assignment_names,
    _http_expression_name,
    _http_expression_protocol,
    _http_router_candidate_names,
    _http_value_protocol,
    _is_relative_to_directory,
    _non_http_router_names,
    _relative_module_name,
    _route_method_decorators,
    _simple_assignment_name,
)
from .architecture_testing import (
    ArchitectureViolation,
    HttpCompositionPolicy,
    HttpEndpointDefinition,
    _AMBIGUOUS_HTTP_APP_PROTOCOL,
    _AMBIGUOUS_HTTP_ROUTER_PROTOCOL,
    _FASTAPI_APP_PROTOCOL,
    _FASTAPI_ROUTER_PROTOCOL,
    _HTTP_APP_PROTOCOLS,
    _HTTP_DIRECT_APP_OWNER_CALLS,
    _HTTP_ROUTER_PROTOCOLS,
    _HTTP_ROUTE_PROTOCOLS,
    _NON_HTTP_ROUTER_PROTOCOL,
    _ROUTE_METHODS,
    _ROUTE_MUTATION_METHODS,
    _dynamic_import_violations,
    _iter_python_files,
    _matches_prefix,
    _resolve_import_from,
    _static_imports,
    _wildcard_import_violations,
)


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


__all__ = [
    "find_http_composition_violations",
    "find_http_endpoint_definitions",
]
