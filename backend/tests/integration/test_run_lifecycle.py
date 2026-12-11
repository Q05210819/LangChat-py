"""Run lifecycle: conversation ownership, conflict locks, admission and partial output.

The upstream model is a controlled ``httpx`` transport; no real provider or PostgreSQL is
required. Streaming through the HTTP layer is exercised with the same wire format the
original frontend consumes.
"""

import asyncio
import json
import secrets
from dataclasses import dataclass

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth import service as auth_service
from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.models.types import ModelMessage
from app.runtime.admission import Admission
from app.runtime.entities import Message, Run
from app.runtime.service import interrupt_stale_runs
from app.runtime.types import RunInput
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


class Body(httpx.AsyncByteStream):
    def __init__(self, pieces: list[bytes], delay: float = 0.0):
        self.pieces = pieces
        self.delay = delay

    async def __aiter__(self):
        for piece in self.pieces:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield piece

    async def aclose(self) -> None:
        return None


def chunk(delta: dict, finish: str | None = None) -> dict:
    return {
        'id': 'chatcmpl-upstream', 'object': 'chat.completion.chunk', 'created': 1,
        'model': 'test-chat',
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }


def sse(chunks: list[dict], usage: dict | None = None) -> bytes:
    pieces = [f'data: {json.dumps(item, ensure_ascii=False)}\n\n'.encode() for item in chunks]
    if usage is not None:
        pieces.append(f'data: {json.dumps({"choices": [], "usage": usage})}\n\n'.encode())
    pieces.append(b'data: [DONE]\n\n')
    return b''.join(pieces)


def success_body(text: str = '你好世界') -> bytes:
    return sse(
        [
            chunk({'role': 'assistant'}),
            chunk({'content': text[:2]}),
            chunk({'content': text[2:]}),
            chunk({}, finish='stop'),
        ],
        usage={'prompt_tokens': 7, 'completion_tokens': 4, 'total_tokens': 11},
    )


class Upstream:
    """Controllable OpenAI-compatible upstream shared by one test."""

    def __init__(self, body: bytes | None = None, delay: float = 0.0, status: int = 200):
        self.seen: list[dict] = []
        self.body = body if body is not None else success_body()
        self.delay = delay
        self.status = status

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(json.loads(request.content))
        if self.status != 200:
            return httpx.Response(self.status, json={'error': {'message': 'controlled'}})
        if self.delay:
            # Split into one SSE event per network write so cancellation can interrupt.
            pieces = [part + b'\n\n' for part in self.body.split(b'\n\n') if part]
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                stream=Body(pieces, self.delay),
            )
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'},
            stream=Body([self.body]),
        )


@dataclass
class Stack:
    client: httpx.AsyncClient
    database: object
    settings: Settings
    app: object
    agent_id: str
    alice: dict
    alice_token: str
    alice_id: str
    bob: dict
    bob_token: str
    bob_id: str


@pytest.fixture
async def stack(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "runtime.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        principal_run_limit=1,
        global_run_limit=2,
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
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            admin, _ = await login(client, 'admin')
            model = await client.post('/api/v1/aigc/models', headers=admin, json={
                'name': '测试模型', 'type': 'CHAT', 'provider': 'OPENAI_COMPATIBLE',
                'model': 'test-chat', 'baseUrl': 'http://model.test/v1',
                'apiKey': 'sk-test', 'contextWindow': 8192, 'maxToken': 1024,
            })
            assert model.json()['data'] is True, model.text
            models = (await client.get('/api/v1/aigc/models', headers=admin)).json()['data']
            model_id = models[0]['id']

            alice, alice_token = await login(client, 'alice')
            bob, bob_token = await login(client, 'bob')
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
            yield Stack(client, database, settings, app, agent_id, alice, alice_token,
                        alice_id, bob, bob_token, bob_id)


async def login(client: httpx.AsyncClient, username: str):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}, \
        response.json()['data']['tokenValue']


async def principal(stack: Stack, token: str):
    async with stack.database.sessions() as db:
        return (await auth_service.authenticate(db, token, stack.settings)).principal


def use_upstream(stack: Stack, upstream: Upstream) -> None:
    transport = httpx.MockTransport(upstream)
    stack.app.state.run_service.client_factory = lambda: httpx.AsyncClient(transport=transport)


def parse_sse(raw: str) -> list[dict | str]:
    parsed: list[dict | str] = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            parsed.append('[DONE]' if data == '[DONE]' else json.loads(data))
    return parsed


async def test_conversation_crud_is_owned_by_the_caller(stack: Stack):
    created = await stack.client.post('/api/v1/chat/conversations', headers=stack.alice, json={
        'agentId': stack.agent_id, 'title': '第一个会话',
    })
    assert created.status_code == 200, created.text
    conversation = created.json()['data']
    conversation_id = conversation['id']
    assert conversation['agentId'] == stack.agent_id
    assert conversation['title'] == '第一个会话'
    assert isinstance(conversation['createTime'], int)

    listed = (await stack.client.get(
        '/api/v1/chat/conversations', headers=stack.alice,
        params={'agentId': stack.agent_id},
    )).json()['data']
    assert [item['id'] for item in listed] == [conversation_id]

    # Another organization member cannot see or mutate it.
    assert (await stack.client.get(
        '/api/v1/chat/conversations', headers=stack.bob,
    )).json()['data'] == []
    assert (await stack.client.put(
        f'/api/v1/chat/conversations/{conversation_id}', headers=stack.bob,
        json={'title': 'hijacked'},
    )).status_code == 404
    assert (await stack.client.delete(
        f'/api/v1/chat/conversations/{conversation_id}', headers=stack.bob,
    )).status_code == 404
    assert (await stack.client.get(
        f'/api/v1/chat/conversations/{conversation_id}/messages', headers=stack.bob,
    )).status_code == 404

    renamed = await stack.client.put(
        f'/api/v1/chat/conversations/{conversation_id}', headers=stack.alice,
        json={'title': '改名后'},
    )
    assert renamed.json()['data'] is True
    listed = (await stack.client.get(
        '/api/v1/chat/conversations', headers=stack.alice,
    )).json()['data']
    assert listed[0]['title'] == '改名后'
    assert (await stack.client.get(
        f'/api/v1/chat/conversations/{conversation_id}/messages', headers=stack.alice,
    )).json()['data'] == []

    removed = await stack.client.delete(
        f'/api/v1/chat/conversations/{conversation_id}', headers=stack.alice,
    )
    assert removed.json()['data'] is True
    assert (await stack.client.get(
        '/api/v1/chat/conversations', headers=stack.alice,
    )).json()['data'] == []
    assert (await stack.client.get(
        f'/api/v1/chat/conversations/{conversation_id}/messages', headers=stack.alice,
    )).status_code == 404


async def test_builder_conversation_is_created_with_fixed_id_and_history_replays(stack: Stack):
    upstream = Upstream()
    use_upstream(stack, upstream)

    response = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id,
        'conversationId': stack.agent_id,  # builder.vue sends the agent id first
        'stream': True,
        'messages': [{'role': 'user', 'content': '你好世界'}],
    })
    assert response.status_code == 200, response.text
    assert response.headers['content-type'].startswith('text/event-stream')
    parsed = parse_sse(response.text)
    assert parsed[-1] == '[DONE]'
    events = [item['choices'][0]['delta'] for item in parsed[:-1]]

    accepted = events[0]['event']
    assert accepted['name'] == 'log.delta'
    assert accepted['detail']['conversation_id'] == stack.agent_id
    assert events[1]['role'] == 'assistant'
    assert ''.join(item.get('content', '') for item in events) == '你好世界'
    completed = next(item['event'] for item in events
                     if item.get('event', {}).get('name') == 'message.completed')
    assert completed['conversation_id'] == stack.agent_id
    assert completed['usage']['total_tokens'] == 11
    assert any(choice['finish_reason'] == 'stop' for choice in
               [item['choices'][0] for item in parsed[:-1]])

    conversations = (await stack.client.get(
        '/api/v1/chat/conversations', headers=stack.alice,
        params={'agentId': stack.agent_id},
    )).json()['data']
    assert [item['id'] for item in conversations] == [stack.agent_id]
    assert conversations[0]['title'] == 'Agent 构建调试'

    messages = (await stack.client.get(
        f'/api/v1/chat/conversations/{stack.agent_id}/messages', headers=stack.alice,
    )).json()['data']
    assert [item['role'] for item in messages] == ['user', 'assistant']
    assert messages[0]['message'] == '你好世界'
    assert messages[1]['message'] == '你好世界'
    assert messages[1]['chatId'] == completed['message_id']

    # The saved events are replayable OpenAI chunks, keyed by the completion id.
    events_payload = (await stack.client.get(
        '/api/v1/aigc/message-events', headers=stack.alice,
        params={'chatId': messages[1]['chatId']},
    )).json()['data']
    assert events_payload
    assert json.loads(events_payload[0]['payloadJson'])['object'] == 'chat.completion.chunk'
    # Deltas are stored one per upstream chunk; replaying them rebuilds the message.
    replayed = ''.join(
        json.loads(item['payloadJson'])['choices'][0]['delta'].get('content') or ''
        for item in events_payload
    )
    assert replayed == '你好世界'

    # The second turn replays business history, not LangGraph checkpoint state.
    second = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'conversationId': stack.agent_id, 'stream': True,
        'messages': [{'role': 'user', 'content': '继续'}],
    })
    assert second.status_code == 200, second.text
    sent = upstream.seen[-1]['messages']
    assert [item['role'] for item in sent] == ['system', 'user', 'assistant', 'user']
    assert sent[0]['content'] == '你是测试助手'
    assert sent[1]['content'] == '你好世界'
    assert sent[2]['content'] == '你好世界'
    assert sent[3]['content'] == '继续'


async def test_same_conversation_conflicts_but_stateless_runs_do_not(stack: Stack):
    use_upstream(stack, Upstream())
    service = stack.app.state.run_service
    alice = await principal(stack, stack.alice_token)
    async with stack.database.sessions.begin() as db:
        conversation_id = 'conv_conflict'
        from app.runtime.entities import Conversation
        db.add(Conversation(id=conversation_id, organization_id='org_default',
                            owner_id=stack.alice_id, agent_id=stack.agent_id,
                            title='并发'))

    def run_input(conversation: str | None):
        return RunInput(agent_id=stack.agent_id, conversation_id=conversation,
                        messages=[ModelMessage('user', '你好')])

    first = await service.start(alice, run_input(conversation_id))
    with pytest.raises(PlatformError) as conflict:
        await service.start(alice, run_input(conversation_id))
    assert conflict.value.code == 'RUN_CONFLICT'
    assert conflict.value.http_status == 409
    assert [event async for event in first.events()]

    # Once the first run is terminal the conversation can be used again.
    second = await service.start(alice, run_input(conversation_id))
    assert [event async for event in second.events()]

    # Stateless runs hold no conversation lock; two may be queued at the same time.
    stateless_one = await service.start(alice, run_input(None))
    stateless_two = await service.start(alice, run_input(None))
    assert [event async for event in stateless_one.events()]
    assert [event async for event in stateless_two.events()]

    # The partial unique index only covers active runs.
    async with stack.database.sessions() as db:
        rows = list(await db.scalars(select(Run).where(Run.conversation_id == conversation_id)))
    assert {row.status for row in rows} == {'COMPLETED'}


async def test_admission_limits_global_and_per_principal_and_releases(stack: Stack):
    admission = Admission(global_limit=2, principal_limit=1)

    async def enter(key: str):
        async with admission.slot(key):
            return True

    async with admission.slot('p1'):
        same_principal = asyncio.create_task(enter('p1'))
        other_principal = asyncio.create_task(enter('p2'))
        await asyncio.sleep(0.05)
        assert not same_principal.done(), 'per-principal limit must block the second slot'
        assert other_principal.done(), 'another principal still fits the global limit'
        # Hold the second global slot explicitly; only then must a third one wait.
        async with admission.slot('p2'):
            third = asyncio.create_task(enter('p3'))
            await asyncio.sleep(0.05)
            assert not third.done(), 'global limit must block the third slot'
        assert await third
    assert await same_principal

    # Slots are released when the body raises.
    with pytest.raises(RuntimeError):
        async with admission.slot('p1'):
            raise RuntimeError('boom')
    async with admission.slot('p1'):
        pass


async def test_admission_evicts_idle_principals_and_keeps_limits(stack: Stack):
    admission = Admission(global_limit=2, principal_limit=1)

    async def enter(key: str):
        async with admission.slot(key):
            return True

    # Many one-shot principals must not accumulate one semaphore each.
    for index in range(100):
        assert await enter(f'principal-{index}')
    assert admission._principals == {}
    assert admission._active == {}

    async with admission.slot('p1'):
        same_principal = asyncio.create_task(enter('p1'))
        other_principal = asyncio.create_task(enter('p2'))
        await asyncio.sleep(0.05)
        assert not same_principal.done(), 'per-principal limit must still block'
        assert other_principal.done()
        # The waiter on p1 keeps its entry (and counter) alive while it is blocked.
        assert admission._active['p1'] == 2
        async with admission.slot('p2'):
            third = asyncio.create_task(enter('p3'))
            await asyncio.sleep(0.05)
            assert not third.done(), 'global limit must still block'
        assert await third
    assert await same_principal

    assert admission._principals == {}
    assert admission._active == {}


async def test_model_failure_cancel_and_disconnect_release_admission(stack: Stack):
    service = stack.app.state.run_service
    alice = await principal(stack, stack.alice_token)

    def run_input():
        return RunInput(agent_id=stack.agent_id,
                        messages=[ModelMessage('user', '你好')])

    # Model failure: run terminates as FAILED and the only principal slot is freed.
    use_upstream(stack, Upstream(status=429))
    failed = await service.start(alice, run_input())
    failed_events = await asyncio.wait_for(
        asyncio.create_task(_drain(failed)), timeout=3,
    )
    assert any(event.type == 'error' for event in failed_events)

    use_upstream(stack, Upstream())
    recovered = await service.start(alice, run_input())
    assert await asyncio.wait_for(asyncio.create_task(_drain(recovered)), timeout=3)

    # Explicit cancel releases the slot and persists one partial assistant message.
    upstream = Upstream(delay=0.05)
    use_upstream(stack, upstream)
    cancelled = await service.start(alice, run_input())
    events = cancelled.events()
    while True:
        event = await asyncio.wait_for(anext(events), timeout=3)
        if event.type == 'message.delta':
            break
    await cancelled.cancel()
    async with asyncio.timeout(3):
        async for _ in events:
            pass

    use_upstream(stack, Upstream())
    after_cancel = await service.start(alice, run_input())
    assert await asyncio.wait_for(asyncio.create_task(_drain(after_cancel)), timeout=3)

    async with stack.database.sessions() as db:
        runs = list(await db.scalars(select(Run).where(Run.id == cancelled.run_id)))
        assistants = list(await db.scalars(select(Message).where(
            Message.chat_id == cancelled.run_id, Message.role == 'assistant',
        )))
    assert runs[0].status == 'CANCELLED'
    assert len(assistants) == 1
    assert assistants[0].message == '你好'

    # Client disconnect (generator closed early) also releases admission.
    upstream = Upstream(delay=0.05)
    use_upstream(stack, upstream)
    disconnected = await service.start(alice, run_input())
    generator = disconnected.events()
    first = await asyncio.wait_for(anext(generator), timeout=3)
    assert first.run_id == disconnected.run_id
    await generator.aclose()

    use_upstream(stack, Upstream())
    after_disconnect = await service.start(alice, run_input())
    assert await asyncio.wait_for(
        asyncio.create_task(_drain(after_disconnect)), timeout=3,
    )


async def _drain(handle):
    return [event async for event in handle.events()]


async def test_restart_interrupts_stale_runs_only(stack: Stack):
    async with stack.database.sessions.begin() as db:
        revision_id = (await db.scalar(select(Run.agent_revision_id).limit(1)))
    if revision_id is None:
        # No run has been created in this test; resolve the latest agent revision.
        from app.agents.service import resolve_agent
        alice = await principal(stack, stack.alice_token)
        async with stack.database.sessions() as db:
            revision_id = (await resolve_agent(db, alice, stack.agent_id)).revision_id

    async with stack.database.sessions.begin() as db:
        rows = [
            Run(organization_id='org_default', principal_id=stack.alice_id,
                agent_id=stack.agent_id, agent_revision_id=revision_id,
                status=status, create_time=1, update_time=1)
            for status in ('QUEUED', 'RUNNING', 'COMPLETED')
        ]
        db.add_all(rows)
        await db.flush()
        ids = [row.id for row in rows]

    count = await interrupt_stale_runs(stack.database)
    assert count == 2
    async with stack.database.sessions() as db:
        statuses = [await db.scalar(select(Run.status).where(Run.id == run_id))
                    for run_id in ids]
    assert statuses == ['INTERRUPTED', 'INTERRUPTED', 'COMPLETED']


async def test_non_stream_completion_returns_platform_result(stack: Stack):
    use_upstream(stack, Upstream())
    response = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'stream': False,
        'messages': [{'role': 'user', 'content': '你好世界'}],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['code'] == 'SUCCESS'
    data = body['data']
    assert data['content'] == '你好世界'
    assert data['conversationId']
    assert data['messageId']
    assert data['finishReason'] == 'stop'
    assert data['usage']['totalTokens'] == 11

    messages = (await stack.client.get(
        f"/api/v1/chat/conversations/{data['conversationId']}/messages",
        headers=stack.alice,
    )).json()['data']
    assert [item['role'] for item in messages] == ['user', 'assistant']


async def test_completion_attachments_round_trip_on_the_user_turn(stack: Stack):
    use_upstream(stack, Upstream())
    attachments = [
        {'type': 'image', 'name': '图.png', 'url': 'https://files.test/图.png'},
        {'type': 'file', 'id': 'file-1', 'size': 1024},
    ]
    response = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'stream': False,
        'messages': [{'role': 'user', 'content': '看附件'}],
        'attachments': attachments,
    })
    assert response.status_code == 200, response.text
    conversation_id = response.json()['data']['conversationId']

    messages = (await stack.client.get(
        f'/api/v1/chat/conversations/{conversation_id}/messages', headers=stack.alice,
    )).json()['data']
    assert [item['role'] for item in messages] == ['user', 'assistant']
    assert isinstance(messages[0]['attachments'], str)
    assert json.loads(messages[0]['attachments']) == attachments
    assert messages[1]['attachments'] is None

    # A completion without attachments persists NULL rather than an empty payload.
    plain = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'stream': False,
        'messages': [{'role': 'user', 'content': '没有附件'}],
    })
    assert plain.status_code == 200, plain.text
    plain_messages = (await stack.client.get(
        f"/api/v1/chat/conversations/{plain.json()['data']['conversationId']}/messages",
        headers=stack.alice,
    )).json()['data']
    assert plain_messages[0]['attachments'] is None


async def test_completion_rejects_model_override(stack: Stack):
    response = await stack.client.post('/api/v1/chat/completions', headers=stack.alice, json={
        'agentId': stack.agent_id, 'stream': False, 'model': 'other-model',
        'messages': [{'role': 'user', 'content': '你好'}],
    })

    assert response.status_code == 400
    assert response.json()['code'] == 'MODEL_OVERRIDE_UNSUPPORTED'
