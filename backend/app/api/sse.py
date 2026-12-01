"""Platform SSE wire format.

The original frontend decodes the response incrementally, splits on ``\\n\\n`` and reads
``data:`` lines. Every event is therefore emitted as one complete JSON document; event
names are never used on the wire and custom runtime events are nested inside
``choices[0].delta.event``. Heartbeats are SSE comments so the original parser ignores
them.
"""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

from app.runtime.types import RunEvent

_DONE = b'data: [DONE]\n\n'


def chunk_for_event(event: RunEvent) -> dict[str, Any]:
    """Convert one internal event into the OpenAI chunk consumed by the frontend."""
    payload = dict(event.payload or {})
    chunk: dict[str, Any] = {
        'id': f'chatcmpl-{event.run_id}',
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': payload.get('model') or '',
        'choices': [{'index': 0, 'delta': {}, 'finish_reason': None}],
    }
    choice = chunk['choices'][0]
    if event.type == 'message.start':
        choice['delta'] = {'role': 'assistant'}
    elif event.type == 'message.delta':
        choice['delta'] = {'content': payload.get('text', '')}
    elif event.type == 'message.stop':
        choice['finish_reason'] = payload.get('finish_reason') or 'stop'
    elif event.type in ('tool.before', 'tool.executed', 'tool.after', 'tool.error'):
        choice['delta'] = {'event': {'name': event.type, 'type': 'tool', **payload}}
    elif event.type.startswith('rag.'):
        choice['delta'] = {'event': {'name': event.type, 'type': 'rag', **payload}}
    elif event.type in ('error', 'timeout'):
        choice['delta'] = {'event': {'name': event.type, 'type': 'error', **payload}}
    elif event.type == 'message.completed':
        choice['delta'] = {'event': {'name': event.type, **payload}}
    else:
        choice['delta'] = {'event': {'name': event.type, **payload}}
    return chunk


def encode_event(event: RunEvent) -> bytes:
    document = json.dumps(chunk_for_event(event), ensure_ascii=False)
    return f'data: {document}\n\n'.encode()


async def platform_sse(
    events: AsyncIterator[RunEvent], heartbeat_seconds: float = 15.0,
) -> AsyncIterator[bytes]:
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=64)

    async def pump() -> None:
        try:
            async for event in events:
                await queue.put(('event', event))
        except Exception as exc:  # surfaced to the consumer below
            await queue.put(('error', exc))
        else:
            await queue.put(('end', None))

    task = asyncio.create_task(pump(), name='platform-sse')
    try:
        while True:
            try:
                kind, value = await asyncio.wait_for(
                    queue.get(), timeout=heartbeat_seconds,
                )
            except TimeoutError:
                if task.done() and task.exception() is not None:
                    raise task.exception()
                yield b': ping\n\n'
                continue
            if kind == 'event':
                yield encode_event(value)
            elif kind == 'error':
                raise value
            else:
                break
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
    yield _DONE
