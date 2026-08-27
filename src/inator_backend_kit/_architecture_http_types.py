"""Source model and protocol-lineage engine for HTTP architecture scans."""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePath

from ._architecture_scopes import _transaction_scope_declarations
from .architecture_testing import (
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
    _HTTP_LINEAGE_MAX_PASSES,
    _HTTP_ROUTER_INSTANCE_PROTOCOLS,
    _HTTP_ROUTER_PROTOCOLS,
    _HTTP_ROUTER_REFERENCE_PROTOCOLS,
    _HTTP_ROUTE_INSTANCE_PROTOCOLS,
    _HTTP_ROUTE_PROTOCOLS,
    _HTTP_ROUTE_REFERENCE_PROTOCOLS,
    _HTTP_SCAN_MAX_LINEAGE_WORK,
    _HTTP_SCAN_MAX_PROTOCOL_BINDINGS,
    _NON_HTTP_ROUTER_PROTOCOL,
    _ROUTE_METHODS,
    _ROUTE_MUTATION_METHODS,
    _STARLETTE_APP_TARGETS,
    _constant_string,
    _matches_prefix,
    _resolve_import_from,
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
