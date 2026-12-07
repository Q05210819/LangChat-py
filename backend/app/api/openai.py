"""OpenAI-compatible Chat Completions for application API keys.

This is a deliberately narrow surface: only core chat fields, no platform envelope and an
SSE stream that carries assistant text plus protocol metadata. Internal runtime events
(log deltas, RAG snippets, tool results, conversation ids) never cross this boundary.

``model`` is a compatibility alias. Routing is always the agent the presented key is bound
to; the requested value is only echoed back.
"""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, model_validator

from app.agents.api_keys import AgentApiKeyService, bound_agent_id
from app.api.errors import PlatformError
from app.billing import entitlements
from app.models.types import ModelMessage
from app.runtime.types import RunEvent, RunInput, RunResult
from app.tenancy.context import set_context

router = APIRouter(tags=['openai'])

_DONE = b'data: [DONE]\n\n'


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra='forbid')

    role: Literal['system', 'user', 'assistant']
    content: str


class StreamOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')

    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    """Core chat fields only. Everything else is rejected explicitly."""

    model_config = ConfigDict(extra='forbid')

    model: str
    messages: list[ChatMessage]
    stream: bool = False
    stream_options: StreamOptions | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    max_completion_tokens: int | None = None
    user: str | None = None
    conversation_id: str | None = None

    @model_validator(mode='after')
    def _single_token_cap(self) -> 'ChatCompletionRequest':
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            raise ValueError('max_tokens 与 max_completion_tokens 不能同时指定')
        return self


def to_run_input(request: ChatCompletionRequest) -> RunInput:
    return RunInput(
        agent_id=request.model,
        conversation_id=request.conversation_id,
        messages=[
            ModelMessage(role=message.role, content=message.content)
            for message in request.messages
        ],
        temperature=request.temperature,
        top_p=request.top_p,
        max_output_tokens=(
            request.max_tokens if request.max_tokens is not None
            else request.max_completion_tokens
        ),
    )


def _chunk(
    run_id: str, model: str, delta: dict, finish_reason: str | None = None,
) -> dict:
    return {
        'id': f'chatcmpl-{run_id}',
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish_reason}],
    }


def _line(payload: dict) -> bytes:
    return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()


async def openai_sse(
    events: AsyncIterator[RunEvent], *, model: str, include_usage: bool,
) -> AsyncIterator[bytes]:
    """Project internal events onto the OpenAI chunk stream, dropping everything else."""
    usage: dict | None = None
    run_id = ''
    async for event in events:
        run_id = event.run_id
        if event.type == 'message.start':
            yield _line(_chunk(run_id, model, {'role': 'assistant'}))
        elif event.type == 'message.delta':
            text = event.payload.get('text') or ''
            if text:
                yield _line(_chunk(run_id, model, {'content': text}))
        elif event.type == 'message.stop':
            reason = event.payload.get('finish_reason') or 'stop'
            yield _line(_chunk(run_id, model, {}, reason))
        elif event.type == 'message.completed':
            # Only the usage counters travel on this surface; conversation ids and
            # message ids stay internal.
            usage = event.payload.get('usage')
    if include_usage and usage:
        yield _line({
            'id': f'chatcmpl-{run_id}',
            'object': 'chat.completion.chunk',
            'created': int(time.time()),
            'model': model,
            'choices': [],
            'usage': usage,
        })
    yield _DONE


def _completion(result: RunResult, model: str) -> dict:
    return {
        'id': f'chatcmpl-{result.run_id}',
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': model,
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': result.content},
            'finish_reason': result.finish_reason or 'stop',
        }],
        'usage': result.usage,
    }


def _bearer(value: str | None) -> str:
    text = (value or '').strip()
    if text.lower().startswith('bearer '):
        return text[len('bearer '):].strip()
    return ''


@router.post('/v1/chat/completions')
async def chat_completions(body: ChatCompletionRequest, request: Request):
    keys = AgentApiKeyService(request.app.state.settings, request.app.state.database)
    principal = await keys.authenticate_agent_key(_bearer(request.headers.get('Authorization')))
    if principal.kind != 'API_KEY':
        raise PlatformError('AUTH_401', '无效的 API Key', 401)

    # API keys are not authenticated through ``current_identity``, so the tenant context
    # has to be established here, before the tenant-scoped plan/subscription read below.
    # ``authenticate_agent_key`` resolved the key inside a bypassed, now-closed session;
    # without this the fail-closed ORM filter rejects ``enforce_rate_limit`` and every
    # subsequent tenant-scoped read (TENANCY_CONTEXT_MISSING).
    set_context(principal.organization_id, principal.user_id or '')

    # The per-organization plan RPM is applied here on the short session before a run is
    # admitted.
    settings = request.app.state.settings
    async with request.app.state.database.sessions() as db:
        await entitlements.enforce_rate_limit(
            db, request.app.state.rate_limiter, principal.organization_id,
            enabled=settings.rate_limit_enabled,
        )

    # The bound agent is resolved from the authenticated key, never from ``model``.
    run_input = replace(to_run_input(body), agent_id=bound_agent_id(principal))
    handle = await request.app.state.run_service.start(principal, run_input)

    if body.stream:
        include_usage = bool(body.stream_options and body.stream_options.include_usage)
        return StreamingResponse(
            openai_sse(handle.events(), model=body.model, include_usage=include_usage),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )

    result = await handle.collect()
    if result.status != 'COMPLETED':
        raise PlatformError(
            result.error_code or 'RUN_FAILED', result.error_message or '运行失败', 502,
        )
    return _completion(result, body.model)
