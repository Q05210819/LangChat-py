"""Application API keys: management, revocation and stateless run isolation.

The upstream model is a controlled ``httpx`` transport. No real provider, PostgreSQL or
Redis is required. These tests exercise the externally visible OpenAI-compatible endpoint
through the real HTTP layer, including authentication and admission.
"""

import asyncio
import json
import secrets
from dataclasses import dataclass

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import func, select, update

from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.runtime.entities import Conversation, Message, Run
from app.settings import Settings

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
    """Returns usage that depends on the request marker, exposing cross-metering."""

    def __init__(self):
        self.seen: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.seen.append(payload)
        marker = payload['messages'][-1]['content']
        usage = (
            {'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11}
            if marker == 'A'
            else {'prompt_tokens': 9, 'completion_tokens': 5, 'total_tokens': 14}
        )
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            stream=Body([success_body(f'回复{marker}', usage)]),
        )


@dataclass
class Stack:
    client: httpx.AsyncClient
    database: object
    settings: Settings
    app: object
    agent_id: str
    alice: dict
    alice_id: str
    bob: dict
    bob_id: str


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "api-keys.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        principal_run_limit=2,
        global_run_limit=4,
        run_timeout_seconds=5,
        model_idle_timeout_seconds=2,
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
            async with database.sessions() as db:
                alice_id = await db.scalar(select(User.id).where(User.username == 'alice'))
                bob_id = await db.scalar(select(User.id).where(User.username == 'bob'))
            yield Stack(client, database, settings, app, agent_id, alice, alice_id,
                        bob, bob_id)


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


async def create_key(stack: Stack, headers: dict, name: str = 'CI') -> dict:
    response = await stack.client.post(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys',
        headers=headers, json={'name': name},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def ask(stack: Stack, raw_key: str, content: str, **extra) -> httpx.Response:
    payload = {
        'model': 'agent',
        'messages': [{'role': 'user', 'content': content}],
        'stream': False,
        **extra,
    }
    return await stack.client.post(
        '/v1/chat/completions',
        headers={'Authorization': f'Bearer {raw_key}'},
        json=payload,
    )


async def test_key_management_masks_list_and_secret_requires_owner(stack: Stack):
    created = await create_key(stack, stack.alice, '生产密钥')
    raw = created['apiKey']
    assert raw.startswith('sk-lc-')
    assert created['name'] == '生产密钥'
    assert created['status'] == 'ENABLED'

    listed = (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.alice,
    )).json()['data']
    assert [item['id'] for item in listed] == [created['id']]
    assert listed[0]['apiKey'] != raw
    assert '****' in listed[0]['apiKey']
    assert listed[0]['callCount'] == 0

    # An ordinary organization member can neither list nor read the secret.
    assert (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.bob,
    )).status_code == 403
    assert (await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{created['id']}/secret", headers=stack.bob,
    )).status_code == 403

    secret = await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{created['id']}/secret", headers=stack.alice,
    )
    assert secret.status_code == 200, secret.text
    assert secret.json()['data']['apiKey'] == raw

    disabled = await stack.client.put(
        f"/api/v1/aigc/agents/api-keys/{created['id']}", headers=stack.alice,
        json={'status': 'DISABLED'},
    )
    assert disabled.json()['data'] is True
    listed = (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.alice,
    )).json()['data']
    assert listed[0]['status'] == 'DISABLED'

    removed = await stack.client.delete(
        f"/api/v1/aigc/agents/api-keys/{created['id']}", headers=stack.alice,
    )
    assert removed.json()['data'] is True
    assert (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.alice,
    )).json()['data'] == []
    # The encrypted original is removed with the key, not left orphaned.
    assert (await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{created['id']}/secret", headers=stack.alice,
    )).status_code == 404


async def test_disabled_key_account_and_agent_block_new_requests(stack: Stack):
    use_upstream(stack, Upstream())
    created = await create_key(stack, stack.alice)
    raw = created['apiKey']

    assert (await ask(stack, raw, 'A')).status_code == 200

    await stack.client.put(
        f"/api/v1/aigc/agents/api-keys/{created['id']}", headers=stack.alice,
        json={'status': 'DISABLED'},
    )
    blocked = await ask(stack, raw, 'A')
    assert blocked.status_code == 401
    assert blocked.json()['error']['type'] == 'authentication_error'

    await stack.client.put(
        f"/api/v1/aigc/agents/api-keys/{created['id']}", headers=stack.alice,
        json={'status': 'ENABLED'},
    )
    assert (await ask(stack, raw, 'A')).status_code == 200

    # Disabling the bound agent blocks the key even while the key stays enabled.
    disabled_agent = await stack.client.put(
        f'/api/v1/aigc/agents/{stack.agent_id}', headers=stack.alice,
        json={'status': 'DISABLED'},
    )
    assert disabled_agent.json()['data'] is True
    blocked = await ask(stack, raw, 'A')
    assert blocked.status_code == 403
    assert blocked.json()['error']['type'] == 'permission_error'
    await stack.client.put(
        f'/api/v1/aigc/agents/{stack.agent_id}', headers=stack.alice,
        json={'status': 'ENABLED'},
    )

    # Disabling the owning account blocks the key as well.
    async with stack.database.sessions.begin() as db:
        await db.execute(update(User).where(User.id == stack.alice_id).values(status=0))
    blocked = await ask(stack, raw, 'A')
    assert blocked.status_code == 401
    async with stack.database.sessions.begin() as db:
        await db.execute(update(User).where(User.id == stack.alice_id).values(status=1))


async def test_same_key_concurrent_stateless_requests_do_not_share_history_or_usage(
    stack: Stack,
):
    upstream = Upstream()
    use_upstream(stack, upstream)
    raw = (await create_key(stack, stack.alice))['apiKey']

    first, second = await asyncio.gather(
        ask(stack, raw, 'A'), ask(stack, raw, 'B'),
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()['choices'][0]['message']['content'] == '回复A'
    assert second.json()['choices'][0]['message']['content'] == '回复B'
    assert first.json()['usage']['total_tokens'] == 11
    assert second.json()['usage']['total_tokens'] == 14

    # Each request carried only its own user turn: no shared stateless history.
    by_marker = {item['messages'][-1]['content']: item for item in upstream.seen}
    assert set(by_marker) == {'A', 'B'}
    for marker, payload in by_marker.items():
        assert [message['role'] for message in payload['messages']] == ['system', 'user']
        assert payload['messages'][-1]['content'] == marker

    # Usage is metered per run, so the key aggregate is the real sum, not one request.
    listed = (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.alice,
    )).json()['data']
    stats = listed[0]
    assert stats['callCount'] == 2
    assert stats['inputTokens'] == 16
    assert stats['outputTokens'] == 9
    assert isinstance(stats['lastCallTime'], int)

    async with stack.database.sessions() as db:
        conversations = list(await db.scalars(select(Conversation).where(
            Conversation.api_key_id == created_key_id(listed[0]),
        )))
        runs = list(await db.scalars(select(Run).where(
            Run.api_key_id == created_key_id(listed[0]),
        )))
    assert len(conversations) == 2
    assert len({row.id for row in conversations}) == 2
    assert {row.status for row in runs} == {'COMPLETED'}


def created_key_id(row: dict) -> str:
    return row['id']


async def test_explicit_conversation_is_scoped_to_the_key(stack: Stack):
    upstream = Upstream()
    use_upstream(stack, upstream)
    first_key = (await create_key(stack, stack.alice, 'key-1'))['apiKey']
    second_key = (await create_key(stack, stack.alice, 'key-2'))['apiKey']

    created = await ask(stack, first_key, 'hi', conversation_id='conv_key1')
    assert created.status_code == 200, created.text

    # A different key cannot resume it.
    foreign = await ask(stack, second_key, 'hijack', conversation_id='conv_key1')
    assert foreign.status_code == 404
    assert foreign.json()['error']['type'] == 'invalid_request_error'

    # Nor can the key creator through the normal user chat entry point.
    user_entry = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'conversationId': 'conv_key1', 'stream': False,
        'messages': [{'role': 'user', 'content': 'hijack'}],
    })
    assert user_entry.status_code == 404

    # The owning key resumes the conversation and replays business history.
    again = await ask(stack, first_key, 'again', conversation_id='conv_key1')
    assert again.status_code == 200, again.text
    sent = upstream.seen[-1]['messages']
    assert [message['role'] for message in sent] == ['system', 'user', 'assistant', 'user']
    assert sent[-1]['content'] == 'again'

    # A user-created conversation is not visible to the key either.
    user_conversation = await stack.client.post(
        '/api/v1/chat/conversations', headers=stack.alice,
        json={'agentId': stack.agent_id, 'title': '用户会话'},
    )
    user_conversation_id = user_conversation.json()['data']['id']
    denied = await ask(stack, first_key, 'x', conversation_id=user_conversation_id)
    assert denied.status_code == 404


async def test_full_messages_transcript_is_forwarded(stack: Stack):
    upstream = Upstream()
    use_upstream(stack, upstream)
    raw = (await create_key(stack, stack.alice))['apiKey']

    response = await ask(
        stack, raw, 'ignored', messages=[
            {'role': 'system', 'content': 'S'},
            {'role': 'user', 'content': 'U1'},
            {'role': 'assistant', 'content': 'A1'},
            {'role': 'user', 'content': 'U2'},
        ],
    )
    assert response.status_code == 200, response.text
    sent = upstream.seen[-1]['messages']
    assert [message['role'] for message in sent] == [
        'system', 'system', 'user', 'assistant', 'user',
    ]
    assert [message['content'] for message in sent] == [
        '你是测试助手', 'S', 'U1', 'A1', 'U2',
    ]


async def test_key_statistics_and_message_log_come_from_real_rows(stack: Stack):
    use_upstream(stack, Upstream())
    created = await create_key(stack, stack.alice)
    raw = created['apiKey']

    assert (await ask(stack, raw, 'A')).status_code == 200
    assert (await ask(stack, raw, 'B')).status_code == 200

    listed = (await stack.client.get(
        f'/api/v1/aigc/agents/{stack.agent_id}/api-keys', headers=stack.alice,
    )).json()['data'][0]
    assert listed['callCount'] == 2
    assert listed['inputTokens'] == 16
    assert listed['outputTokens'] == 9
    assert listed['lastCallTime'] is not None

    async with stack.database.sessions() as db:
        persisted = await db.scalar(select(func.count(Message.id)).join(
            Conversation, Conversation.id == Message.conversation_id,
        ).where(Conversation.api_key_id == created['id']))
    assert persisted == 4

    log = await stack.client.get(
        f"/api/v1/aigc/agents/api-keys/{created['id']}/messages", headers=stack.alice,
    )
    assert log.status_code == 200, log.text
    rows = log.json()['data']
    assert len(rows) == 4
    assert sorted(row['role'] for row in rows) == ['assistant', 'assistant', 'user', 'user']
    assert {'A', 'B', '回复A', '回复B'} == {row['message'] for row in rows}
