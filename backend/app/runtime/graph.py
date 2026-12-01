"""Real LangGraph standard graph for one run.

The graph has a single model node today; T7/T9 add retrieval and tool nodes as additional
nodes/edges without changing the run service. Custom stream mode carries canonical
``ModelChunk`` objects to the service. The checkpointer is keyed by ``run_id`` only for
in-run recovery; conversation history is always read from business messages.
"""

import asyncio
from contextlib import suppress
from typing import TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from app.api.errors import PlatformError
from app.models.types import ModelRequest
from app.runtime.context import RunContext
from app.runtime.types import RunCancelled
from app.settings import Settings


class GraphState(TypedDict, total=False):
    run_id: str
    text: str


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
    async def model_node(state: GraphState) -> GraphState:
        writer = get_stream_writer()
        iterator = context.adapter.stream(ModelRequest(
            messages=context.messages, sampling=context.sampling,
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
    builder.add_node('model', model_node)
    builder.add_edge(START, 'model')
    builder.add_edge('model', END)
    return builder.compile(checkpointer=InMemorySaver())
