"""Compile a validated workflow definition into a LangGraph ``StateGraph``.

The compiler is deliberately separate from persistence and HTTP: it takes a validated
definition plus a :class:`WorkflowRuntime` (principal, model adapter, retrieval, tools) and
returns a graph that emits internal ``workflow.*`` stream payloads. The run service adapts
those payloads into versioned ``RunEvent`` envelopes, so node code never knows about SSE.
"""

from __future__ import annotations

import asyncio
import json
import operator
import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Callable, TypedDict

import jsonschema
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.knowledge.retrieval import RetrievalRequest, RetrievalService
from app.models.types import ModelMessage, ModelRequest, SamplingParams, Usage
from app.runtime.types import RunCancelled
from app.tools.registry import ToolRegistry
from app.tools.types import ToolCall

_VARIABLE = re.compile(r'\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}')


def _merge_outputs(left: dict, right: dict) -> dict:
    merged = dict(left or {})
    merged.update(right or {})
    return merged


class WorkflowState(TypedDict, total=False):
    variables: dict[str, Any]
    outputs: Annotated[dict[str, Any], _merge_outputs]
    steps: Annotated[int, operator.add]
    usage: dict[str, int]


@dataclass
class WorkflowRuntime:
    run_id: str
    principal: Principal
    definition: dict[str, Any]
    variables: dict[str, Any]
    adapter: Any
    sampling: SamplingParams
    cancel: asyncio.Event
    retrieval: RetrievalService | None = None
    tools: ToolRegistry | None = None
    child_runner: Callable[[str, dict[str, Any]], Any] | None = None
    tool_timeout_seconds: float = 30
    usage: Usage = field(default_factory=Usage)

    def check_cancelled(self) -> None:
        if self.cancel.is_set():
            raise RunCancelled('run cancelled')


def render_prompt(template: str, variables: dict[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        value = variables.get(match.group(1))
        return '' if value is None else str(value)

    return _VARIABLE.sub(replace, template or '')


def resolve_binding(binding: str, state: WorkflowState) -> Any:
    if binding.startswith('variables.'):
        return (state.get('variables') or {}).get(binding[len('variables.'):])
    parts = binding.split('.')
    if len(parts) != 3 or parts[0] != 'nodes':
        return None
    outputs = (state.get('outputs') or {}).get(parts[1]) or {}
    if isinstance(outputs, dict):
        return outputs.get(parts[2])
    return outputs


def evaluate_expression(expression: dict[str, Any], state: WorkflowState) -> bool:
    if 'and' in expression:
        return all(evaluate_expression(item, state) for item in expression['and'])
    if 'or' in expression:
        return any(evaluate_expression(item, state) for item in expression['or'])
    if 'not' in expression:
        return not evaluate_expression(expression['not'], state)
    left = resolve_binding(expression['path'], state)
    op = expression['op']
    value = expression.get('value')
    if op == 'is_null':
        return left is None
    if op == 'eq':
        return left == value
    if op == 'ne':
        return left != value
    if op in ('gt', 'gte', 'lt', 'lte'):
        if not _numeric(left) or not _numeric(value):
            return False
        return {
            'gt': left > value, 'gte': left >= value,
            'lt': left < value, 'lte': left <= value,
        }[op]
    if op in ('in', 'not_in'):
        try:
            found = left in value
        except TypeError:
            found = False
        return found if op == 'in' else not found
    if op == 'contains':
        try:
            return value in left
        except TypeError:
            return False
    return False


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compile_workflow(runtime: WorkflowRuntime, checkpointer: Any = None):
    definition = runtime.definition
    nodes = definition.get('nodes') or []
    edges = definition.get('edges') or []
    builder = StateGraph(WorkflowState)
    node_by_id = {node['id']: node for node in nodes}

    for node in nodes:
        builder.add_node(node['id'], _node_function(node, runtime, node_by_id))

    start_id = next(node['id'] for node in nodes if node['type'] == 'start')
    builder.add_edge(START, start_id)

    outgoing: dict[str, list[dict[str, Any]]] = {}
    for edge in edges:
        outgoing.setdefault(edge['from']['nodeId'], []).append(edge)

    for node in nodes:
        node_id = node['id']
        if node['type'] == 'end':
            builder.add_edge(node_id, END)
            continue
        if node['type'] == 'condition':
            targets = {
                edge['from']['port']: edge['to']['nodeId']
                for edge in outgoing.get(node_id, [])
            }
            builder.add_conditional_edges(
                node_id,
                _condition_router(node, runtime),
                {'true': targets.get('true', END), 'false': targets.get('false', END)},
            )
            continue
        if node['type'] == 'approval':
            # APPROVE follows the ``approved`` port, REJECT the ``rejected`` one. A port
            # without an edge terminates the branch.
            targets = {
                edge['from']['port']: edge['to']['nodeId']
                for edge in outgoing.get(node_id, [])
            }
            builder.add_conditional_edges(
                node_id,
                _approval_router(node_id),
                {
                    'approved': targets.get('approved', END),
                    'rejected': targets.get('rejected', END),
                },
            )
            continue
        for edge in outgoing.get(node_id, []):
            builder.add_edge(node_id, edge['to']['nodeId'])

    return builder.compile(checkpointer=checkpointer)


def _condition_router(node: dict[str, Any], runtime: WorkflowRuntime):
    expression = node['config']['expression']

    def route(state: WorkflowState) -> str:
        runtime.check_cancelled()
        return 'true' if evaluate_expression(expression, state) else 'false'

    return route


def _approval_router(node_id: str):
    def route(state: WorkflowState) -> str:
        output = (state.get('outputs') or {}).get(node_id) or {}
        return 'rejected' if output.get('rejected') else 'approved'

    return route


def _node_function(
    node: dict[str, Any], runtime: WorkflowRuntime, node_by_id: dict[str, dict[str, Any]],
):
    node_id = node['id']
    node_type = node['type']
    config = node['config']

    async def run(state: WorkflowState) -> dict[str, Any]:
        runtime.check_cancelled()
        writer = get_stream_writer()
        if node_type == 'approval':
            # LangGraph replays this node from the top when the interrupt resumes, so the
            # approval.required event is emitted by the run service from the checkpoint's
            # interrupt payload instead of here (no duplicate event on resume).
            decision = interrupt({
                'nodeId': node_id,
                'approvalId': f'{runtime.run_id}:{node_id}',
                'title': config.get('title') or '',
                'inputSchema': config.get('inputSchema') or {},
                # Internal only: the run service turns this into approval.required's
                # deadlineAt; the value never reaches the client as node config.
                'timeoutSeconds': config.get('timeoutSeconds'),
            })
            if not isinstance(decision, dict):
                decision = {'decision': 'REJECT', 'values': {}}
            approved = decision.get('decision') == 'APPROVE'
            writer({
                'kind': 'workflow.node', 'event': 'started',
                'nodeId': node_id, 'nodeType': node_type,
            })
            writer({
                'kind': 'workflow.node', 'event': 'completed',
                'nodeId': node_id, 'nodeType': node_type,
            })
            return {
                'outputs': {node_id: {
                    'approved': decision.get('values') if approved else {},
                    'rejected': not approved,
                    'decision': decision.get('decision'),
                }},
                'steps': 1,
            }
        writer({
            'kind': 'workflow.node', 'event': 'started',
            'nodeId': node_id, 'nodeType': node_type,
        })
        try:
            result = await _execute(node, config, runtime, state, writer)
        except RunCancelled:
            raise
        except PlatformError:
            raise
        except Exception as exc:  # node failures become one terminal run.failed
            raise PlatformError(
                'WORKFLOW_NODE_FAILED', f'节点 {node_id} 执行失败', 500,
            ) from exc
        writer({
            'kind': 'workflow.node', 'event': 'completed',
            'nodeId': node_id, 'nodeType': node_type,
        })
        return {
            'outputs': {node_id: result},
            'steps': 1,
            'usage': _usage_dict(runtime.usage),
        }

    return run


async def _execute(
    node: dict[str, Any],
    config: dict[str, Any],
    runtime: WorkflowRuntime,
    state: WorkflowState,
    writer: Callable[[dict], None],
) -> dict[str, Any]:
    node_type = node['type']
    if node_type in ('start', 'end', 'condition'):
        if node_type == 'end' and config.get('inputBinding'):
            return {'output': resolve_binding(config['inputBinding'], state)}
        return {}
    if node_type == 'model':
        return await _model(config, runtime, state, writer)
    if node_type == 'retrieve':
        return await _retrieve(config, runtime, state, writer)
    if node_type == 'tool':
        return await _tool(config, runtime, state)
    if node_type == 'subAgent':
        return await _sub_agent(config, runtime, state)
    raise PlatformError('WORKFLOW_NODE_TYPE', f'不支持的节点类型 {node_type}', 400)


async def _model(
    config: dict[str, Any],
    runtime: WorkflowRuntime,
    state: WorkflowState,
    writer: Callable[[dict], None],
) -> dict[str, Any]:
    bindings = {
        key: resolve_binding(path, state)
        for key, path in (config.get('inputBindings') or {}).items()
    }
    prompt = render_prompt(config.get('prompt') or '', state.get('variables') or {})
    messages = [ModelMessage('system', prompt or 'You are a workflow node.')]
    if bindings:
        messages.append(ModelMessage(
            'user', json.dumps(bindings, ensure_ascii=False, default=str),
        ))
    elif state.get('variables'):
        messages.append(ModelMessage(
            'user', json.dumps(state['variables'], ensure_ascii=False, default=str),
        ))
    else:
        messages.append(ModelMessage('user', '请执行当前节点。'))
    text = ''
    async for chunk in runtime.adapter.stream(ModelRequest(
        messages=tuple(messages), sampling=runtime.sampling,
    )):
        runtime.check_cancelled()
        if chunk.type == 'TEXT' and chunk.text:
            text += chunk.text
            writer({'kind': 'chunk', 'text': chunk.text})
        elif chunk.type == 'USAGE' and chunk.usage is not None:
            runtime.usage = chunk.usage
    schema = config.get('outputSchema')
    if isinstance(schema, dict):
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise PlatformError(
                'WORKFLOW_OUTPUT_SCHEMA', '模型输出不是合法 JSON', 502,
            ) from exc
        try:
            jsonschema.validate(value, schema)
        except jsonschema.ValidationError as exc:
            raise PlatformError(
                'WORKFLOW_OUTPUT_SCHEMA', '模型输出不符合 outputSchema', 502,
            ) from exc
        return {'result': value}
    return {'result': text}


async def _retrieve(
    config: dict[str, Any],
    runtime: WorkflowRuntime,
    state: WorkflowState,
    writer: Callable[[dict], None],
) -> dict[str, Any]:
    if runtime.retrieval is None:
        raise PlatformError('WORKFLOW_RETRIEVAL_UNAVAILABLE', '检索服务不可用', 500)
    query = resolve_binding(config.get('queryBinding') or '', state)
    if not isinstance(query, str):
        query = '' if query is None else str(query)
    hits = await runtime.retrieval.retrieve(RetrievalRequest(
        principal=runtime.principal,
        knowledge_ids=tuple(config.get('knowledgeIds') or ()),
        query=query,
        top_k=config.get('topK'),
    ))
    items = [hit.reference() for hit in hits]
    writer({'kind': 'rag', 'items': items})
    return {'hits': items}


async def _tool(
    config: dict[str, Any], runtime: WorkflowRuntime, state: WorkflowState,
) -> dict[str, Any]:
    tool_id = config.get('toolId') or ''
    if runtime.tools is None or runtime.tools.get(tool_id) is None:
        raise PlatformError(
            'WORKFLOW_TOOL_UNAVAILABLE', f'工具 {tool_id} 不可用', 400,
        )
    arguments = {
        key: resolve_binding(path, state)
        for key, path in (config.get('inputBindings') or {}).items()
    }
    result = await runtime.tools.execute(
        ToolCall(
            id=f'{runtime.run_id}:{tool_id}',
            name=tool_id,
            arguments=json.dumps(arguments, ensure_ascii=False, default=str),
        ),
        timeout_seconds=runtime.tool_timeout_seconds,
    )
    if result.status != 'completed':
        if config.get('required', False):
            raise PlatformError(
                'WORKFLOW_TOOL_FAILED', result.content or '工具执行失败', 500,
            )
        return {'result': {'status': result.status, 'content': result.content}}
    return {'result': {'status': result.status, 'content': result.content}}


async def _sub_agent(
    config: dict[str, Any], runtime: WorkflowRuntime, state: WorkflowState,
) -> dict[str, Any]:
    if runtime.child_runner is None:
        raise PlatformError('WORKFLOW_SUBAGENT_UNAVAILABLE', '子智能体不可用', 400)
    inputs = {
        key: resolve_binding(path, state)
        for key, path in (config.get('inputBindings') or {}).items()
    }
    text = await runtime.child_runner(config.get('agentRevisionId') or '', inputs)
    return {'result': {'output': text}}


def _usage_dict(usage: Usage) -> dict[str, int]:
    return {
        'promptTokens': usage.prompt_tokens or 0,
        'completionTokens': usage.completion_tokens or 0,
        'totalTokens': usage.total_tokens or 0,
    }
