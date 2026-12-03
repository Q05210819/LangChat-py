"""Real LangGraph standard graph for one run.

The graph retrieves scoped knowledge (when the agent binds any) and then calls the model.
Custom stream mode carries canonical ``ModelChunk``/``rag`` objects to the service. The
checkpointer is keyed by ``run_id`` only for in-run recovery; conversation history is
always read from business messages.
"""

import asyncio
from contextlib import suppress
from typing import Any, TypedDict
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.knowledge.retrieval import KnowledgeHit, RetrievalRequest
from app.models.types import ModelMessage, ModelRequest
from app.runtime.context import RunContext
from app.runtime.types import RunCancelled
from app.settings import Settings
from app.tools.registry import ToolRegistry
from app.tools.types import ToolCall, ToolResult


def tool_audit(
    principal: Principal, tools: ToolRegistry | None, name: str, call_id: str,
) -> dict[str, str]:
    """Fields shared by ``tool.before``/``tool.executed`` for independent auditing."""
    definition = tools.get(name) if tools is not None else None
    return {
        'call_id': call_id,
        'principal_id': principal.user_id or principal.subject_id,
        'tool_id': (definition.tool_id if definition is not None else None) or '',
    }


class GraphState(TypedDict, total=False):
    run_id: str
    text: str
    retrieval: str
    extra: tuple[ModelMessage, ...]
    tool_calls: tuple[dict[str, Any], ...]
    tool_count: int


def _retrieval_message(hits: list[KnowledgeHit]) -> ModelMessage:
    lines = ['以下是知识库检索到的参考资料，回答时优先依据这些内容，并注明引用的文档：']
    for number, hit in enumerate(hits, 1):
        lines.append(
            f'[{number}] {hit.knowledge_name} / {hit.document_name}\n{hit.content}',
        )
    return ModelMessage('system', '\n\n'.join(lines))


def _with_retrieval(
    messages: tuple[ModelMessage, ...], block: str,
) -> tuple[ModelMessage, ...]:
    context_message = ModelMessage('system', block)
    if messages and messages[0].role == 'system':
        return (messages[0], context_message, *messages[1:])
    return (context_message, *messages)


async def _next_chunk(iterator, cancel: asyncio.Event, idle_seconds: float):
    """Race the upstream read against cancellation and the model idle timeout."""
    next_task = asyncio.ensure_future(anext(iterator))
    cancel_task = asyncio.ensure_future(cancel.wait())
    try:
        done, _ = await asyncio.wait(
            {next_task, cancel_task}, timeout=idle_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            next_task.cancel()
            with suppress(BaseException):
                await next_task
            raise PlatformError('MODEL_TIMEOUT', '模型响应超时', 504)
        if cancel_task in done:
            next_task.cancel()
            with suppress(BaseException):
                await next_task
            raise RunCancelled()
        return next_task.result()
    finally:
        cancel_task.cancel()
        with suppress(BaseException):
            await cancel_task


def build_graph(settings: Settings, context: RunContext, cancel: asyncio.Event):
    async def retrieve_node(state: GraphState) -> GraphState:
        if context.retrieval is None or not context.knowledge_ids:
            return {}
        query = next(
            (message.content for message in reversed(context.messages)
             if message.role == 'user'),
            '',
        )
        try:
            hits = await context.retrieval.retrieve(RetrievalRequest(
                principal=context.principal,
                knowledge_ids=list(context.knowledge_ids),
                query=query,
                agent_revision_id=context.agent.revision_id,
            ))
        except PlatformError as exc:
            # Policy is re-checked at retrieval time; a revoked share aborts the run.
            if exc.http_status == 403:
                raise PlatformError(
                    'AGENT_KB_DENIED', '无权使用智能体绑定的知识库', 403,
                ) from exc
            raise
        writer = get_stream_writer()
        writer({'kind': 'rag', 'items': [hit.reference() for hit in hits]})
        if not hits:
            return {}
        return {'retrieval': _retrieval_message(hits).content}

    async def model_node(state: GraphState) -> GraphState:
        writer = get_stream_writer()
        extra = tuple(state.get('extra') or ())
        messages = tuple(context.messages) + extra
        block = state.get('retrieval')
        if block:
            messages = _with_retrieval(messages, block)
        iterator = context.adapter.stream(ModelRequest(
            messages=messages, tools=context.tool_specs, sampling=context.sampling,
        ))
        parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        try:
            while True:
                try:
                    chunk = await _next_chunk(
                        iterator, cancel, settings.model_idle_timeout_seconds,
                    )
                except StopAsyncIteration:
                    break
                writer({'kind': 'chunk', 'chunk': chunk})
                if chunk.type == 'TEXT' and chunk.text:
                    parts.append(chunk.text)
                elif chunk.type == 'TOOL_DELTA' and chunk.tool_call is not None:
                    delta = chunk.tool_call
                    slot = calls.setdefault(
                        delta.index, {'id': '', 'name': '', 'arguments': ''},
                    )
                    if delta.id:
                        slot['id'] = delta.id
                    if delta.name:
                        slot['name'] = delta.name
                    if delta.arguments:
                        slot['arguments'] += delta.arguments
        finally:
            with suppress(BaseException):
                await iterator.aclose()

        text = ''.join(parts)
        tool_calls = tuple(
            {
                'id': slot['id'] or f'call_{index}',
                'type': 'function',
                'function': {
                    'name': slot['name'],
                    'arguments': slot['arguments'] or '{}',
                },
            }
            for index, slot in sorted(calls.items()) if slot['name']
        )
        result: GraphState = {'run_id': state.get('run_id', ''), 'text': text}
        if tool_calls:
            assistant = ModelMessage('assistant', text, tool_calls=tool_calls)
            result['extra'] = extra + (assistant,)
            result['tool_calls'] = tool_calls
        return result

    async def tool_node(state: GraphState) -> GraphState:
        writer = get_stream_writer()
        calls = tuple(state.get('tool_calls') or ())
        executed = state.get('tool_count', 0)
        if executed + len(calls) > settings.max_tool_calls:
            raise PlatformError('TOOL_LIMIT_EXCEEDED', '工具调用次数超过限制', 400)
        extra = tuple(state.get('extra') or ())
        for call in calls:
            function = call.get('function') or {}
            name = str(function.get('name') or '')
            arguments = str(function.get('arguments') or '')
            call_id = str(call.get('id') or '')
            request_id = uuid4().hex
            # The call id, principal and backing resource are on both events so an
            # operation-level approval can be audited independently of the tool name.
            audit = tool_audit(context.principal, context.tools, name, call_id)
            writer({'kind': 'tool', 'event': 'tool.before', 'payload': {
                'arguments': arguments,
                'request_id': request_id,
                'status': 'running',
                'tool_name': name,
                **audit,
            }})
            if context.tools is None:
                result = ToolResult(call_id, 'failed', '工具未启用')
            else:
                result = await context.tools.execute(
                    ToolCall(id=call_id, name=name, arguments=arguments),
                    timeout_seconds=settings.tool_timeout_seconds,
                )
            writer({'kind': 'tool', 'event': 'tool.executed', 'payload': {
                'arguments': arguments,
                'failed': result.failed,
                'request_id': request_id,
                'result': result.content,
                'status': result.status,
                'tool_name': name,
                **audit,
            }})
            extra += (ModelMessage('tool', result.content, tool_call_id=call_id),)
        return {
            'extra': extra,
            'tool_calls': (),
            'tool_count': executed + len(calls),
        }

    def after_model(state: GraphState) -> str:
        return 'tool' if state.get('tool_calls') else END

    builder = StateGraph(GraphState)
    builder.add_node('retrieve', retrieve_node)
    builder.add_node('model', model_node)
    builder.add_node('tool', tool_node)
    builder.add_edge(START, 'retrieve')
    builder.add_edge('retrieve', 'model')
    builder.add_conditional_edges('model', after_model, {'tool': 'tool', END: END})
    builder.add_edge('tool', 'model')
    return builder.compile(checkpointer=InMemorySaver())
