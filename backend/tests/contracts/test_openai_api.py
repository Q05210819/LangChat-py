"""Externally visible OpenAI-compatible Chat Completions.

The contract is intentionally narrow: core chat fields only, no platform envelope on
``/v1`` paths, and an SSE stream that exposes text and protocol metadata but never internal
events (log deltas, RAG snippets, tool results). The upstream model is a controlled
``httpx`` transport; PostgreSQL and Redis are not required.
"""

import json
import secrets
from dataclasses import dataclass

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

import app.tenancy.filter as tenancy_filter
from app.api.openai import ChatCompletionRequest, to_run_input
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.billing.entities import Plan, Subscription
from app.db import Base
from app.main import create_app
from app.settings import Settings
from app.tenancy.context import reset_context

PASSWORD = secrets.token_urlsafe(20)


class Body(httpx.AsyncByteStream):
    def __init__(self, pieces: list[bytes]):
        self.pieces = pieces

    async def __aiter__(self):
        for piece in self.pieces:
            yield piece

    async def aclose(self) -> None:
        return None


def chunk(delta: dict, finish: str | None = None) -> dict:
    return {
        'id': 'chatcmpl-upstream', 'object': 'chat.completion.chunk', 'created': 1,
        'model': 'test-chat',
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }


def success_body(text: str, usage: dict) -> bytes:
    pieces = [
        chunk({'role': 'assistant'}),
        chunk({'content': text}),
        chunk({}, finish='stop'),
        {'choices': [], 'usage': usage},
        '[DONE]',
    ]
    return b''.join(
        f'data: {piece if isinstance(piece, str) else json.dumps(piece)}\n\n'.encode()
        for piece in pieces
    )


class Upstream:
    def __init__(self):
        self.seen: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.seen.append(payload)
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            stream=Body([success_body('回复A', {
                'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11,
            })]),
        )


@dataclass
class Stack:
    client: httpx.AsyncClient
    database: object
    settings: Settings
    app: object
    agent_id: str
    alice: dict
    bob: dict


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "openai-contract.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        principal_run_limit=2,
        global_run_limit=4,
        run_timeout_seconds=5,
        model_idle_timeout_seconds=2,
        # The product default; pinned so the plan-RPM path below is always exercised.
        rate_limit_enabled=True,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username in ('alice', 'bob'):
                db.add(User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
            # A non-zero plan RPM makes ``enforce_rate_limit`` read the tenant-scoped
            # subscription before any run is admitted, exactly as in production.
            db.add(Plan(id='plan_rpm', code='RPM', name='RPM', rate_limit_rpm=600))
            await db.flush()
            db.add(Subscription(
                organization_id=settings.default_organization_id,
                plan_id='plan_rpm',
                status='ACTIVE',
                current_period_start=0,
                current_period_end=10**15,
            ))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            admin, _ = await login(client, 'admin')
            model = await client.post('/api/v1/aigc/models', headers=admin, json={
                'name': '测试模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
                'model': 'test-chat', 'baseUrl': 'http://model.test/v1',
                'apiKey': 'sk-test', 'contextWindow': 8192, 'maxToken': 1024,
            })
            assert model.json()['data'] is True, model.text
            model_id = (await client.get(
                '/api/v1/aigc/models', headers=admin,
            )).json()['data'][0]['id']

            alice, _ = await login(client, 'alice')
            bob, _ = await login(client, 'bob')
            created = await client.post('/api/v1/aigc/agents', headers=alice, json={
                'agentName': '测试助手', 'status': 'ENABLED', 'visibility': 'PRIVATE',
                'systemPrompt': '你是测试助手', 'reasoningModelId': model_id,
            })
            assert created.json()['data'] is True, created.text
            agent_id = (await client.get(
                '/api/v1/aigc/agents', headers=alice,
            )).json()['data'][0]['id']
            yield Stack(client, database, settings, app, agent_id, alice, bob)


async def login(client: httpx.AsyncClient, username: str):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    token = response.json()['data']['tokenValue']
    return {'Authorization': token}, token


def use_upstream(stack: Stack, upstream: Upstream) -> None:
    transport = httpx.MockTransport(upstream)
    stack.app.state.run_service.client_factory = lambda: httpx.AsyncClient(
        transport=transport,
    )


async def create_key(stack: Stack, headers: dict) -> str:
    response = await stack.client.post(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys',
        headers=headers, json={'name': 'CI'},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']['apiKey']


def parse_sse(raw: str) -> list:
    events: list = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            if line.startswith('data:'):
                value = line[len('data:'):].strip()
                events.append(value if value == '[DONE]' else json.loads(value))
    return events


async def ask(stack: Stack, raw: str, content: str, **extra) -> httpx.Response:
    payload = {
        'model': 'agent',
        'messages': [{'role': 'user', 'content': content}],
        'stream': False,
        **extra,
    }
    return await stack.client.post(
        '/v1/chat/completions',
        headers={'Authorization': f'Bearer {raw}'},
        json=payload,
    )


async def test_non_stream_completion_is_openai_shaped(stack: Stack):
    use_upstream(stack, Upstream())
    raw = await create_key(stack, stack.alice)

    response = await ask(stack, raw, 'A')
    assert response.status_code == 200, response.text
    body = response.json()

    # No platform envelope: the external surface is an OpenAI object, nothing else.
    assert 'code' not in body and 'data' not in body and 'requestId' not in body
    assert body['object'] == 'chat.completion'
    assert body['id'].startswith('chatcmpl-')
    assert body['model'] == 'agent'
    choice = body['choices'][0]
    assert choice['index'] == 0
    assert choice['message'] == {'role': 'assistant', 'content': '回复A'}
    assert choice['finish_reason'] == 'stop'
    assert body['usage'] == {
        'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11,
    }


async def test_stream_exposes_text_but_no_internal_events(stack: Stack):
    use_upstream(stack, Upstream())
    raw = await create_key(stack, stack.alice)

    response = await ask(stack, raw, 'A', stream=True)
    assert response.headers['content-type'].startswith('text/event-stream')
    events = parse_sse(response.text)
    assert events[-1] == '[DONE]'
    chunks = [event for event in events if event != '[DONE]']
    assert chunks[0]['choices'][0]['delta'] == {'role': 'assistant'}
    content = ''.join(
        item['choices'][0]['delta'].get('content', '') for item in chunks
    )
    assert content == '回复A'
    assert any(
        item['choices'][0]['finish_reason'] == 'stop'
        and not item['choices'][0]['delta']
        for item in chunks
    )

    for item in chunks:
        assert item['object'] == 'chat.completion.chunk'
        assert item['id'].startswith('chatcmpl-')
        for choice in item['choices']:
            assert set(choice.get('delta') or {}) <= {'role', 'content'}
            assert 'event' not in (choice.get('delta') or {})
        serialized = json.dumps(item)
        for marker in (
            'log.delta', 'rag.retrieved', 'tool.before', 'tool.executed',
            'message.completed', 'conversation_id', 'trace',
        ):
            assert marker not in serialized


async def test_usage_chunk_only_when_requested_and_comes_from_this_run(stack: Stack):
    use_upstream(stack, Upstream())
    raw = await create_key(stack, stack.alice)

    plain = await ask(stack, raw, 'A', stream=True)
    plain_chunks = [e for e in parse_sse(plain.text) if e != '[DONE]']
    assert all(item['choices'] for item in plain_chunks)

    requested = await ask(
        stack, raw, 'A', stream=True,
        stream_options={'include_usage': True},
    )
    chunks = [e for e in parse_sse(requested.text) if e != '[DONE]']
    usage_chunks = [item for item in chunks if not item['choices']]
    assert len(usage_chunks) == 1
    assert usage_chunks[0]['usage'] == {
        'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11,
    }
    # Usage always belongs to the run that produced this stream.
    assert set(usage_chunks[0]) >= {'id', 'object', 'usage'}
    assert usage_chunks[0]['id'].startswith('chatcmpl-')


async def test_external_errors_use_openai_error_objects(stack: Stack):
    missing = await stack.client.post('/v1/chat/completions', json={
        'model': 'agent', 'messages': [{'role': 'user', 'content': 'x'}],
    })
    assert missing.status_code == 401
    assert set(missing.json()) == {'error'}
    assert missing.json()['error']['type'] == 'authentication_error'

    unknown = await ask(stack, 'sk-lc-not-a-real-key', 'x')
    assert unknown.status_code == 401
    assert unknown.json()['error']['type'] == 'authentication_error'

    use_upstream(stack, Upstream())
    raw = await create_key(stack, stack.alice)

    unsupported = await ask(stack, raw, 'x', tools=[])
    assert unsupported.status_code == 400
    body = unsupported.json()
    assert set(body) == {'error'}
    assert body['error']['type'] == 'invalid_request_error'

    conflicting = await ask(stack, raw, 'x', max_tokens=8, max_completion_tokens=8)
    assert conflicting.status_code == 400
    assert conflicting.json()['error']['type'] == 'invalid_request_error'

    # Platform validation errors must not leak the platform envelope either.
    malformed = await stack.client.post(
        '/v1/chat/completions', headers={'Authorization': f'Bearer {raw}'},
        json={'messages': [{'role': 'user', 'content': 'x'}]},
    )
    assert malformed.status_code == 400
    assert set(malformed.json()) == {'error'}


async def test_model_field_is_a_compatibility_alias_for_the_bound_agent(stack: Stack):
    upstream = Upstream()
    use_upstream(stack, upstream)
    raw = await create_key(stack, stack.alice)

    response = await ask(stack, raw, 'A', model='gpt-4o-mini')
    assert response.status_code == 200, response.text
    assert response.json()['model'] == 'gpt-4o-mini'
    # Routing is always the key's bound agent, never the caller-supplied alias.
    assert upstream.seen[-1]['messages'][0] == {
        'role': 'system', 'content': '你是测试助手',
    }


async def test_rate_limit_enabled_agent_key_sets_tenant_context(stack: Stack, monkeypatch):
    """An API-key call must set the tenant context before the plan RPM read.

    With the production switches on (strict tenancy enforcement + ``rate_limit_enabled``),
    ``enforce_rate_limit`` -> ``resolve_plan`` reads the tenant-scoped ``subscriptions``
    table. ``authenticate_agent_key`` resolved the key inside a bypassed session that is
    already closed, so without an explicit ``set_context`` the fail-closed ORM filter
    turns every API-key chat call into a 500 ``TENANCY_CONTEXT_MISSING``.
    """
    use_upstream(stack, Upstream())
    raw = await create_key(stack, stack.alice)

    # The shared suite disables enforcement for legacy tests; opt back in so this request
    # exercises the same fail-closed filter as the deployment.
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', True)
    reset_context()

    response = await ask(stack, raw, 'A')

    assert response.status_code == 200, response.text
    assert 'TENANCY_CONTEXT_MISSING' not in response.text
    choice = response.json()['choices'][0]
    assert choice['message'] == {'role': 'assistant', 'content': '回复A'}


def test_to_run_input_maps_supported_core_fields():
    request = ChatCompletionRequest.model_validate({
        'model': 'agent',
        'messages': [
            {'role': 'system', 'content': 'S'},
            {'role': 'user', 'content': 'U'},
            {'role': 'assistant', 'content': 'A'},
        ],
        'stream': False,
        'temperature': 0.2,
        'top_p': 0.9,
        'max_tokens': 64,
        'user': 'someone',
        'conversation_id': 'conv-1',
    })
    run_input = to_run_input(request)
    assert run_input.agent_id == 'agent'
    assert run_input.conversation_id == 'conv-1'
    assert [(m.role, m.content) for m in run_input.messages] == [
        ('system', 'S'), ('user', 'U'), ('assistant', 'A'),
    ]
    assert run_input.temperature == 0.2
    assert run_input.top_p == 0.9
    assert run_input.max_output_tokens == 64

    completion_cap = ChatCompletionRequest.model_validate({
        'model': 'agent', 'messages': [{'role': 'user', 'content': 'U'}],
        'max_completion_tokens': 32,
    })
    assert to_run_input(completion_cap).max_output_tokens == 32


def test_chat_request_rejects_unsupported_fields():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate({
            'model': 'agent', 'messages': [{'role': 'user', 'content': 'U'}],
            'n': 2,
        })
    with pytest.raises(ValidationError):
        ChatCompletionRequest.model_validate({
            'model': 'agent', 'messages': [{'role': 'user', 'content': 'U'}],
            'tools': [{'type': 'function'}],
        })
