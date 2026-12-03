"""Pure workflow-definition validator (no database, no network).

``validate_definition`` returns a list of ``{path, code, message}`` issues and never raises
on malformed input, so the same function serves the save/publish paths, the ``/validate``
endpoint and template instantiation. Every check is local to the JSON document; reference
authorization (knowledge/tool/agent) is performed by the service because it needs a
database session and a principal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = 1

NODE_TYPES = ('start', 'end', 'model', 'retrieve', 'tool', 'condition', 'subAgent', 'approval')
VARIABLE_TYPES = ('STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'OBJECT', 'ARRAY', 'FILE_REF')
PORT_TYPES = ('STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'OBJECT', 'ARRAY', 'FILE_REF', 'NULL')
EXPRESSION_OPS = ('eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'in', 'not_in', 'contains', 'is_null')

_ID = re.compile(r'^[A-Za-z][A-Za-z0-9_\-]{0,63}$')
_VARIABLE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_PATH = re.compile(r'^(variables|nodes)\.[A-Za-z0-9_\-]+(\.[A-Za-z0-9_\-]+)?$')


@dataclass(frozen=True)
class WorkflowLimits:
    max_nodes: int = 100
    max_edges: int = 300
    max_depth: int = 32
    max_steps: int = 100
    max_expression_depth: int = 8
    max_operands: int = 32
    max_top_k: int = 50


DEFAULT_LIMITS = WorkflowLimits()

# Input/output ports per node type. ``ANY`` is used on the sink side of data edges.
_PORTS: dict[str, tuple[dict[str, str], dict[str, str]]] = {
    'start': ({}, {'main': 'OBJECT'}),
    'end': ({'input': 'ANY'}, {}),
    'model': ({'input': 'OBJECT'}, {'result': 'STRING'}),
    'retrieve': ({'input': 'OBJECT'}, {'hits': 'ARRAY'}),
    'tool': ({'input': 'OBJECT'}, {'result': 'OBJECT'}),
    'condition': ({'input': 'OBJECT'}, {'true': 'BOOLEAN', 'false': 'BOOLEAN'}),
    'subAgent': ({'input': 'OBJECT'}, {'result': 'OBJECT'}),
    'approval': ({'input': 'OBJECT'}, {'approved': 'OBJECT', 'rejected': 'BOOLEAN'}),
}


def _output_ports(node: dict[str, Any]) -> dict[str, str]:
    """Output ports for a node, taking declared config into account.

    A model node that declares ``outputSchema`` produces an OBJECT; without one it
    produces the raw STRING completion.
    """
    if node['type'] == 'model':
        declared = node['config'].get('outputSchema')
        return {'result': 'OBJECT' if isinstance(declared, dict) else 'STRING'}
    return _PORTS[node['type']][1]

_CONFIG_KEYS: dict[str, set[str]] = {
    'start': set(),
    'end': {'inputBinding'},
    'model': {'routeScene', 'prompt', 'inputBindings', 'outputSchema'},
    'retrieve': {'knowledgeIds', 'queryBinding', 'topK', 'retrievalProfile'},
    'tool': {'toolId', 'inputBindings', 'required', 'approvalRequired'},
    'condition': {'expression'},
    'subAgent': {'agentRevisionId', 'inputBindings', 'maxSteps'},
    'approval': {'title', 'instructions', 'inputSchema', 'timeoutSeconds'},
}


class _Issues:
    def __init__(self) -> None:
        self.items: list[dict[str, str]] = []

    def add(self, path: str, code: str, message: str) -> None:
        self.items.append({'path': path, 'code': code, 'message': message})


def validate_definition(
    definition: Any, limits: WorkflowLimits = DEFAULT_LIMITS,
) -> list[dict[str, str]]:
    issues = _Issues()
    if not isinstance(definition, dict):
        issues.add('$', 'WORKFLOW_TYPE', 'definition 必须是对象')
        return issues.items
    _unknown_keys(issues, definition, {'schemaVersion', 'variables', 'nodes', 'edges'}, '$')
    if definition.get('schemaVersion') != SCHEMA_VERSION:
        issues.add('$.schemaVersion', 'WORKFLOW_SCHEMA_VERSION', 'schemaVersion 必须为 1')

    variables = _variables(issues, definition.get('variables'))
    nodes = definition.get('nodes')
    edges = definition.get('edges')
    if not isinstance(nodes, list):
        issues.add('$.nodes', 'WORKFLOW_TYPE', 'nodes 必须是数组')
        nodes = []
    if not isinstance(edges, list):
        issues.add('$.edges', 'WORKFLOW_TYPE', 'edges 必须是数组')
        edges = []

    if len(nodes) > limits.max_nodes:
        issues.add('$.nodes', 'WORKFLOW_LIMIT_NODES', f'节点数不能超过 {limits.max_nodes}')
    if len(edges) > limits.max_edges:
        issues.add('$.edges', 'WORKFLOW_LIMIT_EDGES', f'边数不能超过 {limits.max_edges}')

    node_map = _nodes(issues, nodes, limits)
    edge_list = _edges(issues, edges, node_map)
    if not node_map:
        return issues.items

    starts = [node for node in node_map.values() if node['type'] == 'start']
    ends = [node for node in node_map.values() if node['type'] == 'end']
    if len(starts) != 1:
        issues.add('$.nodes', 'WORKFLOW_ENTRY', '必须且只能有一个 start 节点')
    if not ends:
        issues.add('$.nodes', 'WORKFLOW_EXIT', '至少需要一个 end 节点')

    _check_ports(issues, edge_list, node_map)
    _check_cycles(issues, edge_list, node_map)
    if starts:
        reachable = _reachable(starts[0]['id'], edge_list)
        for node in node_map.values():
            if node['id'] not in reachable:
                issues.add(
                    f'$.nodes[{node["index"]}]', 'WORKFLOW_UNREACHABLE',
                    f'节点 {node["id"]} 无法从 start 到达',
                )
        depth = _max_depth(starts[0]['id'], edge_list)
        if depth > limits.max_depth:
            issues.add('$.nodes', 'WORKFLOW_LIMIT_DEPTH', f'最大深度不能超过 {limits.max_depth}')

    if len(node_map) > limits.max_steps:
        issues.add('$.nodes', 'WORKFLOW_LIMIT_STEPS', f'总步数不能超过 {limits.max_steps}')

    _check_configs(issues, node_map, edge_list, variables, limits)
    return issues.items


def definition_variables(definition: dict[str, Any]) -> list[dict[str, Any]]:
    variables = definition.get('variables')
    return variables if isinstance(variables, list) else []


def _unknown_keys(issues: _Issues, value: dict, allowed: set[str], path: str) -> None:
    for key in value:
        if key not in allowed:
            issues.add(f'{path}.{key}', 'WORKFLOW_UNKNOWN_FIELD', f'未知字段 {key}')


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _variables(issues: _Issues, raw: Any) -> dict[str, str]:
    declared: dict[str, str] = {}
    if raw is None:
        return declared
    if not isinstance(raw, list):
        issues.add('$.variables', 'WORKFLOW_TYPE', 'variables 必须是数组')
        return declared
    for index, item in enumerate(raw):
        path = f'$.variables[{index}]'
        if not isinstance(item, dict):
            issues.add(path, 'WORKFLOW_TYPE', '变量必须是对象')
            continue
        _unknown_keys(issues, item, {'name', 'type', 'required', 'default', 'description'}, path)
        name = item.get('name')
        if not isinstance(name, str) or not _VARIABLE.match(name):
            issues.add(f'{path}.name', 'WORKFLOW_VARIABLE_NAME', '变量名不合法')
            continue
        if name in declared:
            issues.add(f'{path}.name', 'WORKFLOW_DUPLICATE_VARIABLE', f'变量 {name} 重复')
        kind = item.get('type')
        if kind not in VARIABLE_TYPES:
            issues.add(f'{path}.type', 'WORKFLOW_VARIABLE_TYPE', '未知变量类型')
            continue
        declared[name] = kind
        if 'required' in item and not isinstance(item['required'], bool):
            issues.add(f'{path}.required', 'WORKFLOW_TYPE', 'required 必须是布尔值')
        if 'description' in item and not isinstance(item['description'], str):
            issues.add(f'{path}.description', 'WORKFLOW_TYPE', 'description 必须是字符串')
        if 'default' in item and item['default'] is not None:
            if not _value_matches(item['default'], kind):
                issues.add(f'{path}.default', 'WORKFLOW_VARIABLE_DEFAULT', '默认值类型不匹配')
    return declared


def _value_matches(value: Any, kind: str) -> bool:
    if kind == 'STRING' or kind == 'FILE_REF':
        return isinstance(value, str)
    if kind == 'INTEGER':
        return _is_int(value)
    if kind == 'NUMBER':
        return _is_int(value) or isinstance(value, float)
    if kind == 'BOOLEAN':
        return isinstance(value, bool)
    if kind == 'ARRAY':
        return isinstance(value, list)
    if kind == 'OBJECT':
        return isinstance(value, dict)
    return False


def _nodes(
    issues: _Issues, raw: list, limits: WorkflowLimits,
) -> dict[str, dict[str, Any]]:
    nodes: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(raw):
        path = f'$.nodes[{index}]'
        if not isinstance(item, dict):
            issues.add(path, 'WORKFLOW_TYPE', '节点必须是对象')
            continue
        _unknown_keys(issues, item, {'id', 'type', 'label', 'config'}, path)
        node_id = item.get('id')
        if not isinstance(node_id, str) or not _ID.match(node_id):
            issues.add(f'{path}.id', 'WORKFLOW_NODE_ID', '节点 id 不合法')
            continue
        if node_id in nodes:
            issues.add(f'{path}.id', 'WORKFLOW_DUPLICATE_NODE', f'节点 id {node_id} 重复')
            continue
        node_type = item.get('type')
        if node_type not in NODE_TYPES:
            issues.add(f'{path}.type', 'WORKFLOW_NODE_TYPE', '未知节点类型')
            continue
        if 'label' in item and not isinstance(item['label'], str):
            issues.add(f'{path}.label', 'WORKFLOW_TYPE', 'label 必须是字符串')
        config = item.get('config')
        if not isinstance(config, dict):
            issues.add(f'{path}.config', 'WORKFLOW_TYPE', 'config 必须是对象')
            continue
        nodes[node_id] = {
            'id': node_id, 'type': node_type, 'config': config, 'index': index,
            'path': path,
        }
    return nodes


def _edges(
    issues: _Issues, raw: list, nodes: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    edges: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        path = f'$.edges[{index}]'
        if not isinstance(item, dict):
            issues.add(path, 'WORKFLOW_TYPE', '边必须是对象')
            continue
        _unknown_keys(issues, item, {'id', 'from', 'to'}, path)
        edge_id = item.get('id')
        if not isinstance(edge_id, str) or not _ID.match(edge_id):
            issues.add(f'{path}.id', 'WORKFLOW_EDGE_ID', '边 id 不合法')
            continue
        if edge_id in seen:
            issues.add(f'{path}.id', 'WORKFLOW_DUPLICATE_EDGE', f'边 id {edge_id} 重复')
            continue
        seen.add(edge_id)
        source = _endpoint(issues, item.get('from'), f'{path}.from', nodes)
        target = _endpoint(issues, item.get('to'), f'{path}.to', nodes)
        if source is None or target is None:
            continue
        edges.append({
            'id': edge_id, 'from': source, 'to': target, 'index': index, 'path': path,
        })
    return edges


def _endpoint(
    issues: _Issues, raw: Any, path: str, nodes: dict[str, dict[str, Any]],
) -> dict[str, str] | None:
    if not isinstance(raw, dict):
        issues.add(path, 'WORKFLOW_TYPE', '端点必须是对象')
        return None
    _unknown_keys(issues, raw, {'nodeId', 'port'}, path)
    node_id = raw.get('nodeId')
    port = raw.get('port')
    if not isinstance(node_id, str) or node_id not in nodes:
        issues.add(f'{path}.nodeId', 'WORKFLOW_ENDPOINT_NODE', '端点节点不存在')
        return None
    if not isinstance(port, str) or not port:
        issues.add(f'{path}.port', 'WORKFLOW_ENDPOINT_PORT', '端点端口不合法')
        return None
    return {'nodeId': node_id, 'port': port}


def _check_ports(
    issues: _Issues, edges: list[dict[str, Any]], nodes: dict[str, dict[str, Any]],
) -> None:
    for edge in edges:
        source = nodes[edge['from']['nodeId']]
        target = nodes[edge['to']['nodeId']]
        out_ports = _output_ports(source)
        in_ports = _PORTS[target['type']][0]
        out_type = out_ports.get(edge['from']['port'])
        in_type = in_ports.get(edge['to']['port'])
        if out_type is None:
            issues.add(
                f'{edge["path"]}.from.port', 'WORKFLOW_PORT_UNKNOWN',
                f'节点 {source["id"]} 没有输出端口 {edge["from"]["port"]}',
            )
            continue
        if in_type is None:
            issues.add(
                f'{edge["path"]}.to.port', 'WORKFLOW_PORT_UNKNOWN',
                f'节点 {target["id"]} 没有输入端口 {edge["to"]["port"]}',
            )
            continue
        # Condition and approval nodes route control flow: the port name selects the
        # branch, it does not carry a data value that must match the target input type.
        if source['type'] in ('condition', 'approval'):
            continue
        if not _port_compatible(out_type, in_type):
            issues.add(
                f'{edge["path"]}.to.port', 'WORKFLOW_PORT_TYPE',
                f'端口类型不兼容: {out_type} -> {in_type}',
            )


def _port_compatible(source: str, target: str) -> bool:
    if source == 'ANY' or target == 'ANY' or source == target:
        return True
    # The only implicit widening permitted by the plan.
    return source == 'INTEGER' and target == 'NUMBER'


def _check_cycles(
    issues: _Issues, edges: list[dict[str, Any]], nodes: dict[str, dict[str, Any]],
) -> None:
    indegree = {node_id: 0 for node_id in nodes}
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in nodes}
    for edge in edges:
        source = edge['from']['nodeId']
        target = edge['to']['nodeId']
        adjacency[source].append(target)
        indegree[target] += 1
    queue = [node_id for node_id, degree in indegree.items() if degree == 0]
    visited = 0
    while queue:
        current = queue.pop()
        visited += 1
        for target in adjacency[current]:
            indegree[target] -= 1
            if indegree[target] == 0:
                queue.append(target)
    if visited != len(nodes):
        remaining = [node_id for node_id, degree in indegree.items() if degree > 0]
        issues.add(
            '$.edges', 'WORKFLOW_CYCLE',
            '工作流不能包含环: ' + ', '.join(sorted(remaining)),
        )


def _reachable(start: str, edges: list[dict[str, Any]]) -> set[str]:
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge['from']['nodeId'], []).append(edge['to']['nodeId'])
    seen = {start}
    stack = [start]
    while stack:
        current = stack.pop()
        for target in adjacency.get(current, []):
            if target not in seen:
                seen.add(target)
                stack.append(target)
    return seen


def _max_depth(start: str, edges: list[dict[str, Any]]) -> int:
    adjacency: dict[str, list[str]] = {}
    for edge in edges:
        adjacency.setdefault(edge['from']['nodeId'], []).append(edge['to']['nodeId'])
    memo: dict[str, int] = {}

    def walk(node_id: str, visiting: frozenset[str]) -> int:
        if node_id in memo:
            return memo[node_id]
        if node_id in visiting:
            return 0
        best = 1
        for target in adjacency.get(node_id, []):
            best = max(best, 1 + walk(target, visiting | {node_id}))
        memo[node_id] = best
        return best

    return walk(start, frozenset())


def _ancestors(node_id: str, edges: list[dict[str, Any]]) -> set[str]:
    reverse: dict[str, list[str]] = {}
    for edge in edges:
        reverse.setdefault(edge['to']['nodeId'], []).append(edge['from']['nodeId'])
    seen: set[str] = set()
    stack = [node_id]
    while stack:
        current = stack.pop()
        for source in reverse.get(current, []):
            if source not in seen:
                seen.add(source)
                stack.append(source)
    return seen


def _check_configs(
    issues: _Issues,
    nodes: dict[str, dict[str, Any]],
    edges: list[dict[str, Any]],
    variables: dict[str, str],
    limits: WorkflowLimits,
) -> None:
    for node in nodes.values():
        config = node['config']
        path = f'{node["path"]}.config'
        _unknown_keys(issues, config, _CONFIG_KEYS[node['type']], path)
        if node['type'] == 'start':
            continue
        allowed_nodes = _ancestors(node['id'], edges)
        paths = _allowed_paths(variables, nodes, allowed_nodes)
        if node['type'] == 'end':
            _binding(issues, config, 'inputBinding', f'{path}.inputBinding', paths)
        elif node['type'] == 'model':
            _required_string(issues, config, 'routeScene', path)
            _required_string(issues, config, 'prompt', path, allow_empty=True)
            _bindings(issues, config.get('inputBindings'), f'{path}.inputBindings', paths)
            if 'outputSchema' in config and config['outputSchema'] is not None:
                if not isinstance(config['outputSchema'], dict):
                    issues.add(f'{path}.outputSchema', 'WORKFLOW_TYPE', 'outputSchema 必须是对象')
        elif node['type'] == 'retrieve':
            knowledge_ids = config.get('knowledgeIds')
            if (
                not isinstance(knowledge_ids, list) or not knowledge_ids
                or any(not isinstance(item, str) or not item for item in knowledge_ids)
            ):
                issues.add(
                    f'{path}.knowledgeIds', 'WORKFLOW_KNOWLEDGE_IDS', 'knowledgeIds 必须是非空字符串数组',
                )
            _binding(issues, config, 'queryBinding', f'{path}.queryBinding', paths)
            top_k = config.get('topK')
            if not _is_int(top_k) or not 1 <= top_k <= limits.max_top_k:
                issues.add(
                    f'{path}.topK', 'WORKFLOW_TOP_K', f'topK 必须在 1..{limits.max_top_k}',
                )
            if 'retrievalProfile' in config and config['retrievalProfile'] is not None:
                if not isinstance(config['retrievalProfile'], dict):
                    issues.add(
                        f'{path}.retrievalProfile', 'WORKFLOW_TYPE', 'retrievalProfile 必须是对象',
                    )
        elif node['type'] == 'tool':
            _required_string(issues, config, 'toolId', path)
            _bindings(issues, config.get('inputBindings'), f'{path}.inputBindings', paths)
            for key in ('required', 'approvalRequired'):
                if key in config and not isinstance(config[key], bool):
                    issues.add(f'{path}.{key}', 'WORKFLOW_TYPE', f'{key} 必须是布尔值')
        elif node['type'] == 'condition':
            expression = config.get('expression')
            if not isinstance(expression, dict):
                issues.add(f'{path}.expression', 'WORKFLOW_EXPRESSION', 'expression 必须是对象')
            else:
                _expression(issues, expression, f'{path}.expression', paths, limits)
        elif node['type'] == 'subAgent':
            _required_string(issues, config, 'agentRevisionId', path)
            _bindings(issues, config.get('inputBindings'), f'{path}.inputBindings', paths)
            max_steps = config.get('maxSteps')
            if not _is_int(max_steps) or not 1 <= max_steps <= limits.max_steps:
                issues.add(
                    f'{path}.maxSteps', 'WORKFLOW_MAX_STEPS',
                    f'maxSteps 必须在 1..{limits.max_steps}',
                )
        elif node['type'] == 'approval':
            _required_string(issues, config, 'title', path)
            if 'instructions' in config and not isinstance(config['instructions'], str):
                issues.add(f'{path}.instructions', 'WORKFLOW_TYPE', 'instructions 必须是字符串')
            schema = config.get('inputSchema')
            if not isinstance(schema, dict):
                issues.add(f'{path}.inputSchema', 'WORKFLOW_TYPE', 'inputSchema 必须是对象')
            if 'timeoutSeconds' in config:
                timeout = config['timeoutSeconds']
                if not _is_int(timeout) or not 1 <= timeout <= 86400:
                    issues.add(
                        f'{path}.timeoutSeconds', 'WORKFLOW_TIMEOUT', 'timeoutSeconds 必须在 1..86400',
                    )


def _required_string(
    issues: _Issues, config: dict, key: str, path: str, *, allow_empty: bool = False,
) -> None:
    value = config.get(key)
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        issues.add(f'{path}.{key}', 'WORKFLOW_REQUIRED', f'{key} 必须是非空字符串')


def _allowed_paths(
    variables: dict[str, str],
    nodes: dict[str, dict[str, Any]],
    allowed_nodes: set[str],
) -> dict[str, str]:
    paths = {f'variables.{name}': kind for name, kind in variables.items()}
    for node_id in allowed_nodes:
        node = nodes.get(node_id)
        if node is None:
            continue
        for port, kind in _output_ports(node).items():
            paths[f'nodes.{node_id}.{port}'] = kind
    return paths


def _binding(
    issues: _Issues, config: dict, key: str, path: str, paths: dict[str, str],
) -> None:
    value = config.get(key)
    if not isinstance(value, str) or not value:
        issues.add(path, 'WORKFLOW_BINDING', f'{key} 必须是绑定路径字符串')
        return
    if not _PATH.match(value) or value not in paths:
        issues.add(path, 'WORKFLOW_BINDING_PATH', f'绑定路径 {value} 不存在或不是上游输出')


def _bindings(issues: _Issues, raw: Any, path: str, paths: dict[str, str]) -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        issues.add(path, 'WORKFLOW_TYPE', 'inputBindings 必须是对象')
        return
    for key, value in raw.items():
        if not isinstance(key, str) or not key:
            issues.add(path, 'WORKFLOW_BINDING', '绑定字段名不合法')
            continue
        if not isinstance(value, str) or not value or value not in paths:
            issues.add(f'{path}.{key}', 'WORKFLOW_BINDING_PATH', f'绑定路径 {value} 不存在或不是上游输出')


def _expression(
    issues: _Issues,
    expression: dict,
    path: str,
    paths: dict[str, str],
    limits: WorkflowLimits,
    *,
    depth: int = 1,
    counter: list[int] | None = None,
) -> None:
    if counter is None:
        counter = [0]
    if depth > limits.max_expression_depth:
        issues.add(path, 'WORKFLOW_EXPRESSION_DEPTH', '表达式嵌套过深')
        return
    keys = set(expression)
    if keys & {'and', 'or'}:
        if len(keys) != 1:
            issues.add(path, 'WORKFLOW_EXPRESSION', 'and/or 表达式只能包含一个键')
            return
        operator = 'and' if 'and' in expression else 'or'
        operands = expression[operator]
        if not isinstance(operands, list) or not operands:
            issues.add(f'{path}.{operator}', 'WORKFLOW_EXPRESSION', 'and/or 需要非空数组')
            return
        for index, operand in enumerate(operands):
            if not isinstance(operand, dict):
                issues.add(f'{path}.{operator}[{index}]', 'WORKFLOW_EXPRESSION', '操作数必须是对象')
                continue
            _expression(
                issues, operand, f'{path}.{operator}[{index}]', paths, limits,
                depth=depth + 1, counter=counter,
            )
        return
    if 'not' in keys:
        if len(keys) != 1 or not isinstance(expression['not'], dict):
            issues.add(path, 'WORKFLOW_EXPRESSION', 'not 需要且仅需要一个对象操作数')
            return
        _expression(
            issues, expression['not'], f'{path}.not', paths, limits,
            depth=depth + 1, counter=counter,
        )
        return
    _leaf(issues, expression, path, paths, counter, limits)


def _leaf(
    issues: _Issues, leaf: dict, path: str, paths: dict[str, str],
    counter: list[int], limits: WorkflowLimits,
) -> None:
    _unknown_keys(issues, leaf, {'path', 'op', 'value'}, path)
    counter[0] += 1
    if counter[0] > limits.max_operands:
        issues.add(path, 'WORKFLOW_EXPRESSION_OPERANDS', '表达式操作数过多')
        return
    target = leaf.get('path')
    op = leaf.get('op')
    if not isinstance(target, str) or target not in paths:
        issues.add(f'{path}.path', 'WORKFLOW_EXPRESSION_PATH', '表达式路径不存在或不是上游输出')
        return
    if op not in EXPRESSION_OPS:
        issues.add(f'{path}.op', 'WORKFLOW_EXPRESSION_OP', '未知比较操作符')
        return
    target_type = paths[target]
    if op == 'is_null':
        if 'value' in leaf:
            issues.add(f'{path}.value', 'WORKFLOW_EXPRESSION_VALUE', 'is_null 不接受 value')
        return
    if 'value' not in leaf:
        issues.add(f'{path}.value', 'WORKFLOW_EXPRESSION_VALUE', '缺少 value')
        return
    value = leaf['value']
    if op in ('gt', 'gte', 'lt', 'lte'):
        if target_type in ('OBJECT', 'ARRAY', 'BOOLEAN', 'NULL'):
            issues.add(f'{path}.path', 'WORKFLOW_EXPRESSION_COMPARE', '该类型不支持大小比较')
        if not (_is_int(value) or isinstance(value, float) or _datetime(value)):
            issues.add(
                f'{path}.value', 'WORKFLOW_EXPRESSION_COMPARE', '只允许数值或日期时间常量',
            )
    elif op == 'contains':
        if target_type not in ('ARRAY', 'STRING', 'ANY'):
            issues.add(f'{path}.path', 'WORKFLOW_EXPRESSION_CONTAINS', 'contains 只支持数组或字符串')
    elif op in ('in', 'not_in'):
        if not isinstance(value, list) or not value:
            issues.add(f'{path}.value', 'WORKFLOW_EXPRESSION_VALUE', 'in/not_in 需要非空数组')
        elif not _homogeneous(value):
            issues.add(f'{path}.value', 'WORKFLOW_EXPRESSION_VALUE', '数组元素类型必须一致')


def _datetime(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(re.match(r'^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?', value))


def _homogeneous(values: list) -> bool:
    def kind(value: Any) -> str:
        if isinstance(value, bool):
            return 'BOOLEAN'
        if _is_int(value):
            return 'INTEGER'
        if isinstance(value, float):
            return 'NUMBER'
        if isinstance(value, str):
            return 'STRING'
        if isinstance(value, list):
            return 'ARRAY'
        if isinstance(value, dict):
            return 'OBJECT'
        return 'NULL'

    kinds = {kind(value) for value in values}
    if kinds <= {'INTEGER', 'NUMBER'}:
        return True
    return len(kinds) == 1 and kinds <= {'STRING', 'BOOLEAN', 'OBJECT', 'ARRAY', 'NULL'}
