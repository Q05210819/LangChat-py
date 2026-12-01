"""Real LangGraph standard graph for one run.

The graph retrieves scoped knowledge (when the agent binds any) and then calls the model.
Custom stream mode carries canonical ``ModelChunk``/``rag`` objects to the service. The
checkpointer is keyed by ``run_id`` only for in-run recovery; conversation history is
always read from business messages.
"""

import asyncio
from contextlib import suppress
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from app.api.errors import PlatformError
from app.knowledge.retrieval import KnowledgeHit, RetrievalRequest
from app.models.types import ModelMessage, ModelRequest
from app.runtime.context import RunContext
from app.runtime.types import RunCancelled
from app.settings import Settings


class GraphState(TypedDict, total=False):
    run_id: str
    text: str
    retrieval: str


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
        messages = context.messages
        block = state.get('retrieval')
        if block:
            messages = _with_retrieval(messages, block)
        iterator = context.adapter.stream(ModelRequest(
            messages=messages, sampling=context.sampling,
        ))
        parts: list[str] = []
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
        finally:
            with suppress(BaseException):
                await iterator.aclose()
        return {'run_id': state.get('run_id', ''), 'text': ''.join(parts)}

    builder = StateGraph(GraphState)
    builder.add_node('retrieve', retrieve_node)
    builder.add_node('model', model_node)
    builder.add_edge(START, 'retrieve')
    builder.add_edge('retrieve', 'model')
    builder.add_edge('model', END)
    return builder.compile(checkpointer=InMemorySaver())
