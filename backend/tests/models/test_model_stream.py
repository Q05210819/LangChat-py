"""Canonical model increments against a controlled OpenAI-compatible upstream."""

import json

import httpx
import pytest

from app.api.errors import PlatformError
from app.models.adapters import create_adapter
from app.models.types import (
    ModelConfig,
    ModelMessage,
    ModelRequest,
    SamplingParams,
    ToolSpec,
)


def config(**overrides) -> ModelConfig:
    values = {
        'provider': 'OPENAI',
        'type': 'CHAT',
        'model': 'test-chat',
        'base_url': 'https://model.test/v1',
        'api_key': 'sk-test',
        'config_json': {},
    }
    values.update(overrides)
    return ModelConfig(**values)


def request(**overrides) -> ModelRequest:
    values = {
        'messages': (ModelMessage(role='user', content='你好'),),
        'sampling': SamplingParams(temperature=0.2, top_p=0.9, max_output_tokens=128),
    }
    values.update(overrides)
    return ModelRequest(**values)


def sse(events, *, done=True, raw_tail='') -> bytes:
    body = ''.join(f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events)
    if done:
        body += 'data: [DONE]\n\n'
    return (body + raw_tail).encode()


def upstream(body: bytes, status: int = 200) -> httpx.MockTransport:
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['request'] = incoming
        seen['body'] = json.loads(incoming.content)
        return httpx.Response(
            status, headers={'content-type': 'text/event-stream'}, content=body,
        )

    return httpx.MockTransport(handler), seen


def chunk(text=None, *, tool_calls=None, finish=None, usage=None, role=None) -> dict:
    delta = {}
    if role:
        delta['role'] = role
    if text is not None:
        delta['content'] = text
    if tool_calls is not None:
        delta['tool_calls'] = tool_calls
    event = {'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}
    if usage is not None:
        event['usage'] = usage
    return event


async def collect(adapter, req):
    return [item async for item in adapter.stream(req)]


async def test_text_stream_maps_content_and_finish_without_inventing_usage():
    transport, seen = upstream(sse([
        chunk(role='assistant'),
        chunk('你'),
        chunk('好世界'),
        chunk(finish='stop'),
    ]))
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(create_adapter(config(), client), request())

    assert ''.join(c.text for c in chunks if c.type == 'TEXT') == '你好世界'
    assert [c.type for c in chunks] == ['TEXT', 'TEXT', 'FINISH']
    assert chunks[-1].finish_reason == 'stop'
    # Missing usage stays unknown internally; it is never synthesized as zero.
    assert all(c.type != 'USAGE' for c in chunks)
    assert all(c.usage is None for c in chunks)

    body = seen['body']
    assert seen['request'].url.path == '/v1/chat/completions'
    assert seen['request'].headers['authorization'] == 'Bearer sk-test'
    assert body['model'] == 'test-chat'
    assert body['stream'] is True
    assert body['messages'] == [{'role': 'user', 'content': '你好'}]
    assert body['temperature'] == 0.2
    assert body['top_p'] == 0.9
    assert body['max_tokens'] == 128


async def test_tool_delta_keeps_index_identity_and_argument_fragments():
    transport, seen = upstream(sse([
        chunk(tool_calls=[{
            'index': 0, 'id': 'call_1', 'type': 'function',
            'function': {'name': 'get_weather', 'arguments': ''},
        }]),
        chunk(tool_calls=[{'index': 0, 'function': {'arguments': '{"city"'}}]),
        chunk(tool_calls=[{'index': 0, 'function': {'arguments': ':"北京"}'}}]),
        chunk(finish='tool_calls'),
    ]))
    tool = ToolSpec(name='get_weather', description='weather', parameters={
        'type': 'object', 'properties': {'city': {'type': 'string'}},
    })
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(create_adapter(config(), client), request(tools=(tool,)))

    deltas = [c.tool_call for c in chunks if c.type == 'TOOL_DELTA']
    assert [d.index for d in deltas] == [0, 0, 0]
    assert deltas[0].id == 'call_1'
    assert deltas[0].name == 'get_weather'
    assert ''.join(d.arguments or '' for d in deltas) == '{"city":"北京"}'
    assert chunks[-1].finish_reason == 'tool_calls'
    assert seen['body']['tools'][0]['function']['name'] == 'get_weather'


async def test_usage_is_emitted_only_when_upstream_reports_it():
    transport, _ = upstream(sse([
        chunk('答'),
        chunk(finish='stop', usage={
            'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10,
        }),
    ]))
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(create_adapter(config(), client), request())

    usage = [c.usage for c in chunks if c.type == 'USAGE']
    assert len(usage) == 1
    assert (usage[0].prompt_tokens, usage[0].completion_tokens, usage[0].total_tokens) == (
        7, 3, 10,
    )


async def test_upstream_429_is_reported_as_rate_limit_not_silent_fallback():
    def handler(incoming):
        return httpx.Response(429, json={'error': {'message': 'slow down'}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = create_adapter(config(), client)
        with pytest.raises(PlatformError) as error:
            await collect(adapter, request())

    assert error.value.code == 'MODEL_RATE_LIMITED'
    assert error.value.http_status == 429


async def test_abnormal_disconnect_without_finish_is_an_error():
    transport, _ = upstream(sse([chunk('半句')], done=False))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(PlatformError) as error:
            await collect(create_adapter(config(), client), request())

    assert error.value.code == 'MODEL_STREAM_INCOMPLETE'
    assert error.value.http_status == 502


async def test_unimplemented_provider_fails_closed_without_switching_provider():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(PlatformError) as error:
            create_adapter(config(provider='AZURE_OPENAI'), client)
    assert error.value.code == 'MODEL_PROVIDER_UNSUPPORTED'


async def test_embedding_capability_and_fingerprint():
    def handler(incoming):
        assert incoming.url.path == '/v1/embeddings'
        payload = json.loads(incoming.content)
        assert payload['model'] == 'test-embed'
        return httpx.Response(200, json={
            'model': 'test-embed',
            'data': [
                {'index': 1, 'embedding': [0.0, 1.0, 0.0]},
                {'index': 0, 'embedding': [1.0, 0.0, 0.0]},
            ],
        })

    embedding = config(type='EMBEDDINGS', model='test-embed', config_json={'dimension': 3})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = create_adapter(embedding, client)
        batch = await adapter.embed(['甲', '乙'])

    assert batch.dimension == 3
    assert batch.model_fingerprint == 'OPENAI:test-embed'
    assert batch.vectors == ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        chat = create_adapter(config(), client)
        with pytest.raises(PlatformError) as error:
            await chat.embed(['甲'])
    assert error.value.code == 'MODEL_CAPABILITY_UNSUPPORTED'
