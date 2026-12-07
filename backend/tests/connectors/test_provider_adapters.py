"""Provider protocol mapping against controlled upstreams.

Every test starts a real adapter over an ``httpx.MockTransport``; no provider is called.
The tests pin the wire contract (URL, auth header, request body, SSE mapping) that a real
service must satisfy, without claiming a live-provider integration.
"""

import json

import httpx
import pytest

from app.api.errors import PlatformError
from app.models.adapters import create_adapter
from app.models.types import (
    EmbeddingBatch,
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
        'base_url': None,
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


def openai_sse(text: str = '答') -> bytes:
    events = [
        {'choices': [{'index': 0, 'delta': {'content': text}}]},
        {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
    ]
    body = ''.join(f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events)
    return (body + 'data: [DONE]\n\n').encode()


def openai_upstream(body: bytes | None = None) -> tuple[httpx.MockTransport, dict]:
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['request'] = incoming
        seen['body'] = json.loads(incoming.content) if incoming.content else None
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            content=body if body is not None else openai_sse(),
        )

    return httpx.MockTransport(handler), seen


async def collect(adapter, req):
    return [item async for item in adapter.stream(req)]


async def test_openai_compatible_requires_an_explicit_base_url():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(PlatformError) as error:
            create_adapter(
                config(provider='OPENAI_COMPATIBLE', base_url=None), client,
            )._chat_url()
    assert error.value.code == 'MODEL_CONFIG_INVALID'
    assert error.value.http_status == 400


@pytest.mark.parametrize(('provider', 'host', 'path'), [
    ('DEEPSEEK', 'api.deepseek.com', '/v1/chat/completions'),
    ('DASHSCOPE', 'dashscope.aliyuncs.com', '/compatible-mode/v1/chat/completions'),
    ('ZHIPU', 'open.bigmodel.cn', '/api/paas/v4/chat/completions'),
    ('VOLCENGINE', 'ark.cn-beijing.volces.com', '/api/v3/chat/completions'),
    ('MINIMAX', 'api.minimax.chat', '/v1/chat/completions'),
    ('OLLAMA', 'localhost', '/v1/chat/completions'),
])
async def test_each_provider_uses_its_own_default_endpoint(provider, host, path):
    transport, seen = openai_upstream()
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(create_adapter(config(provider=provider), client), request())

    incoming = seen['request']
    assert incoming.url.host == host
    assert incoming.url.path == path
    assert ''.join(c.text for c in chunks if c.type == 'TEXT') == '答'
    assert chunks[-1].type == 'FINISH'


@pytest.mark.parametrize('provider', ['DEEPSEEK', 'MINIMAX'])
async def test_providers_without_embedding_capability_reject_it_before_http(provider):
    calls: list[str] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        calls.append(str(incoming.url))
        return httpx.Response(200, json={'data': []})

    embedding = config(
        provider=provider, type='EMBEDDINGS', model='embed', config_json={'dimension': 3},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = create_adapter(embedding, client)
        with pytest.raises(PlatformError) as error:
            await adapter.embed(['甲'])

    assert error.value.code == 'MODEL_CAPABILITY_UNSUPPORTED'
    assert error.value.http_status == 400
    assert calls == []


async def test_openai_compatible_embeddings_requests_json_and_parses_batch():
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['accept'] = incoming.headers['accept']
        seen['body'] = json.loads(incoming.content)
        return httpx.Response(200, json={
            'data': [
                {'index': 1, 'embedding': [0.0, 1.0, 0.0]},
                {'index': 0, 'embedding': [1.0, 0.0, 0.0]},
            ],
        })

    embedding = config(
        provider='DASHSCOPE', type='EMBEDDINGS', model='text-embedding-test',
        config_json={'dimension': 3},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await create_adapter(embedding, client).embed(['甲', '乙'])

    assert seen['accept'] == 'application/json'
    assert 'text/event-stream' not in seen['accept']
    assert seen['body'] == {
        'model': 'text-embedding-test', 'input': ['甲', '乙'],
    }
    assert isinstance(batch, EmbeddingBatch)
    assert batch.vectors == ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0))
    assert batch.dimension == 3
    assert batch.model_fingerprint == 'DASHSCOPE:text-embedding-test'


async def test_openai_compatible_embeddings_rejects_an_sse_body():
    def handler(incoming: httpx.Request) -> httpx.Response:
        assert incoming.headers['accept'] == 'application/json'
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            content=b'data: {"data": [{"index": 0, "embedding": [1.0]}]}\n\n',
        )

    embedding = config(
        provider='DASHSCOPE', type='EMBEDDINGS', model='text-embedding-test',
        config_json={'dimension': 1},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(PlatformError) as error:
            await create_adapter(embedding, client).embed(['甲'])

    assert error.value.code == 'MODEL_EMBEDDING_INVALID'
    assert error.value.http_status == 502


async def test_openai_compatible_streaming_still_requests_sse():
    transport, seen = openai_upstream()
    async with httpx.AsyncClient(transport=transport) as client:
        await collect(create_adapter(config(provider='DASHSCOPE'), client), request())

    assert seen['request'].headers['accept'] == 'text/event-stream'


async def test_ollama_needs_no_key_and_does_not_pull_a_missing_model():
    calls: list[str] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        calls.append(incoming.url.path)
        assert 'authorization' not in incoming.headers
        return httpx.Response(404, json={'error': 'model not found'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = create_adapter(
            config(provider='OLLAMA', model='missing-model', api_key=None), client,
        )
        with pytest.raises(PlatformError) as error:
            await collect(adapter, request())

    assert error.value.code == 'MODEL_UPSTREAM_ERROR'
    # Never call /api/pull or another model-management endpoint.
    assert calls == ['/v1/chat/completions']


@pytest.mark.parametrize(('provider', 'include_usage'), [
    ('OPENAI', True),
    ('DEEPSEEK', True),
    ('DASHSCOPE', True),
    ('VOLCENGINE', True),
    ('ZHIPU', False),
    ('MINIMAX', False),
    ('OLLAMA', False),
])
async def test_stream_options_only_sent_where_usage_streaming_is_supported(
    provider, include_usage,
):
    transport, seen = openai_upstream()
    async with httpx.AsyncClient(transport=transport) as client:
        await collect(create_adapter(config(provider=provider), client), request())

    assert ('stream_options' in seen['body']) is include_usage


async def test_provider_auth_failure_is_reported_without_echoing_upstream_body():
    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={'error': {'message': 'bad key sk-test'}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = create_adapter(config(provider='DASHSCOPE'), client)
        with pytest.raises(PlatformError) as error:
            await collect(adapter, request())

    assert error.value.code == 'MODEL_AUTH_FAILED'
    assert error.value.http_status == 502
    assert 'sk-test' not in error.value.message


def gemini_event(payload: dict) -> bytes:
    return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode()


def gemini_upstream(events: list[dict], status: int = 200) -> tuple[httpx.MockTransport, dict]:
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['request'] = incoming
        seen['body'] = json.loads(incoming.content)
        return httpx.Response(
            status, headers={'content-type': 'text/event-stream'},
            content=b''.join(gemini_event(event) for event in events),
        )

    return httpx.MockTransport(handler), seen


async def test_gemini_stream_maps_url_auth_usage_and_finish_reason():
    transport, seen = gemini_upstream([
        {'candidates': [{'content': {'role': 'model', 'parts': [{'text': '你'}]}}]},
        {'candidates': [{'content': {'role': 'model', 'parts': [{'text': '好'}]}}]},
        {
            'candidates': [{'content': {'role': 'model', 'parts': []}, 'finishReason': 'STOP'}],
            'usageMetadata': {
                'promptTokenCount': 7, 'candidatesTokenCount': 2, 'totalTokenCount': 9,
            },
        },
    ])
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(
            create_adapter(config(provider='GEMINI', model='gemini-test'), client), request(),
        )

    incoming = seen['request']
    assert incoming.url.path == '/v1beta/models/gemini-test:streamGenerateContent'
    assert incoming.url.params['alt'] == 'sse'
    assert incoming.headers['x-goog-api-key'] == 'sk-test'
    assert 'authorization' not in incoming.headers
    assert seen['body'] == {
        'contents': [{'role': 'user', 'parts': [{'text': '你好'}]}],
        'generationConfig': {
            'temperature': 0.2, 'topP': 0.9, 'maxOutputTokens': 128,
        },
    }
    assert ''.join(c.text for c in chunks if c.type == 'TEXT') == '你好'
    usage = [c.usage for c in chunks if c.type == 'USAGE'][0]
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (7, 2, 9)
    assert chunks[-1].type == 'FINISH'
    assert chunks[-1].finish_reason == 'stop'


async def test_gemini_maps_system_tool_call_and_tool_result_messages():
    transport, seen = gemini_upstream([
        {
            'candidates': [{
                'content': {'role': 'model', 'parts': [
                    {'functionCall': {'name': 'get_weather', 'args': {'city': '北京'}}},
                ]},
                'finishReason': 'STOP',
            }],
        },
    ])
    tool = ToolSpec(name='get_weather', description='weather', parameters={
        'type': 'object', 'properties': {'city': {'type': 'string'}},
    })
    req = request(
        messages=(
            ModelMessage(role='system', content='你是助手'),
            ModelMessage(role='user', content='北京天气'),
            ModelMessage(role='assistant', content='', tool_calls=(
                {
                    'id': 'call_1', 'type': 'function',
                    'function': {'name': 'get_weather', 'arguments': '{"city":"北京"}'},
                },
            )),
            ModelMessage(role='tool', content='晴 26 度', tool_call_id='call_1'),
        ),
        tools=(tool,),
    )
    async with httpx.AsyncClient(transport=transport) as client:
        chunks = await collect(
            create_adapter(config(provider='GEMINI', model='gemini-test'), client), req,
        )

    body = seen['body']
    assert body['systemInstruction'] == {'parts': [{'text': '你是助手'}]}
    assert body['contents'][0] == {'role': 'user', 'parts': [{'text': '北京天气'}]}
    assert body['contents'][1]['role'] == 'model'
    assert body['contents'][1]['parts'][0]['functionCall']['name'] == 'get_weather'
    assert body['contents'][1]['parts'][0]['functionCall']['args'] == {'city': '北京'}
    assert body['contents'][2]['role'] == 'user'
    assert body['contents'][2]['parts'][0]['functionResponse']['name'] == 'get_weather'
    assert body['tools'] == [{'functionDeclarations': [{
        'name': 'get_weather',
        'description': 'weather',
        'parameters': {
            'type': 'object', 'properties': {'city': {'type': 'string'}},
        },
    }]}]

    delta = next(c.tool_call for c in chunks if c.type == 'TOOL_DELTA')
    assert delta.index == 0
    assert delta.name == 'get_weather'
    assert json.loads(delta.arguments) == {'city': '北京'}


async def test_gemini_blocked_prompt_fails_loudly():
    transport, _ = gemini_upstream([
        {'promptFeedback': {'blockReason': 'SAFETY'}},
    ])
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(PlatformError) as error:
            await collect(create_adapter(config(provider='GEMINI'), client), request())

    assert error.value.code == 'MODEL_CONTENT_BLOCKED'
    assert error.value.http_status == 502


async def test_gemini_requires_a_key_and_validates_embedding_dimension():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(PlatformError) as error:
            create_adapter(config(provider='GEMINI', api_key=None), client)._headers()
    assert error.value.code == 'MODEL_CREDENTIAL_MISSING'

    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        seen['request'] = incoming
        seen['body'] = json.loads(incoming.content)
        return httpx.Response(200, json={
            'embeddings': [{'values': [0.0, 1.0, 0.0]}, {'values': [1.0, 0.0, 0.0]}],
        })

    embedding = config(
        provider='GEMINI', type='EMBEDDINGS', model='text-embedding-test',
        config_json={'dimension': 3},
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = await create_adapter(embedding, client).embed(['甲', '乙'])

    assert seen['request'].url.path == (
        '/v1beta/models/text-embedding-test:batchEmbedContents'
    )
    assert seen['body']['requests'][0] == {
        'model': 'models/text-embedding-test',
        'content': {'parts': [{'text': '甲'}]},
    }
    assert batch.dimension == 3
    assert batch.model_fingerprint == 'GEMINI:text-embedding-test'
    assert batch.vectors == ((0.0, 1.0, 0.0), (1.0, 0.0, 0.0))
