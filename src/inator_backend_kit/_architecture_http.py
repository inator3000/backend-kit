"""Recursive static FastAPI composition analysis.

The stable public API remains in :mod:`inator_backend_kit.architecture_testing`.
This focused implementation module is loaded lazily by that facade.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePath

from ._architecture_scopes import _transaction_scope_declarations
from .architecture_testing import (
    ArchitectureViolation,
    HttpCompositionPolicy,
    HttpEndpointDefinition,
    _AMBIGUOUS_HTTP_APP_INSTANCE_PROTOCOL,
    _AMBIGUOUS_HTTP_APP_PROTOCOL,
    _AMBIGUOUS_HTTP_ROUTER_INSTANCE_PROTOCOL,
    _AMBIGUOUS_HTTP_ROUTER_PROTOCOL,
    _AMBIGUOUS_HTTP_ROUTE_INSTANCE_PROTOCOL,
    _AMBIGUOUS_HTTP_ROUTE_PROTOCOL,
    _FASTAPI_APP_INSTANCE_PROTOCOL,
    _FASTAPI_APP_PROTOCOL,
    _FASTAPI_APP_TARGETS,
    _FASTAPI_ROUTER_INSTANCE_PROTOCOL,
    _FASTAPI_ROUTER_PROTOCOL,
    _FASTAPI_ROUTER_TARGETS,
    _FASTAPI_ROUTE_INSTANCE_PROTOCOL,
    _FASTAPI_ROUTE_PROTOCOL,
    _FASTAPI_ROUTE_TARGETS,
    _HTTP_APP_INSTANCE_PROTOCOLS,
    _HTTP_APP_PROTOCOLS,
    _HTTP_APP_REFERENCE_PROTOCOLS,
    _HTTP_DIRECT_APP_OWNER_CALLS,
    _HTTP_LINEAGE_MAX_PASSES,
    _HTTP_ROUTER_INSTANCE_PROTOCOLS,
    _HTTP_ROUTER_PROTOCOLS,
    _HTTP_ROUTER_REFERENCE_PROTOCOLS,
    _HTTP_ROUTE_INSTANCE_PROTOCOLS,
    _HTTP_ROUTE_PROTOCOLS,
    _HTTP_ROUTE_REFERENCE_PROTOCOLS,
    _HTTP_SCAN_MAX_AST_NODES,
    _HTTP_SCAN_MAX_LINEAGE_WORK,
    _HTTP_SCAN_MAX_MODULES,
    _HTTP_SCAN_MAX_PROTOCOL_BINDINGS,
    _NON_HTTP_ROUTER_PROTOCOL,
    _ROUTE_METHODS,
    _ROUTE_MUTATION_METHODS,
    _ROUTE_REFLECTION_NAMES,
    _STARLETTE_APP_TARGETS,
    _constant_string,
    _dynamic_import_violations,
    _iter_python_files,
    _matches_prefix,
    _module_bindings,
    _module_name,
    _parse_file,
    _resolve_import_from,
    _static_imports,
    _wildcard_import_violations,
)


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


__all__ = [
    "find_http_composition_violations",
    "find_http_endpoint_definitions",
]
