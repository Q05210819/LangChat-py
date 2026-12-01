"""Runtime RAG: retrieval is wired into the LangGraph run and references stream out.

The embeddings and chat upstreams are one controlled ``httpx`` transport. Indexing is
delivered by the inline job dispatcher after the API transaction commits, and the run
re-embeds the query and emits ``rag.retrieved`` with the same reference shape the
original frontend consumes.
"""

import json
import secrets

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.main import create_app
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


def vector(text: str) -> list[float]:
    return [1.0, 0.0, 0.0] if 'alpha' in text else [0.0, 1.0, 0.0]


class Upstream:
    def __init__(self):
        self.embed_requests: list[dict] = []
        self.chat_requests: list[dict] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path.endswith('/embeddings'):
            self.embed_requests.append(body)
            return httpx.Response(200, json={'data': [
                {'index': index, 'embedding': vector(text)}
                for index, text in enumerate(body['input'])
            ]})
        self.chat_requests.append(body)
        events = [
            {'choices': [{'index': 0, 'delta': {'role': 'assistant'},
                          'finish_reason': None}]},
            {'choices': [{'index': 0, 'delta': {'content': '根据资料回答'},
                          'finish_reason': None}]},
            {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]},
        ]
        payload = ''.join(
            f'data: {json.dumps(event, ensure_ascii=False)}\n\n' for event in events
        ) + 'data: [DONE]\n\n'
        return httpx.Response(
            200, headers={'content-type': 'text/event-stream'}, content=payload.encode(),
        )


@pytest.fixture
async def rag_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "rag.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            db.add(User(organization_id='org_default', username='alice', status=1,
                        password_hash=hash_password(PASSWORD)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, app


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_model(client, headers, name, type_, model):
    response = await client.post('/api/v1/aigc/models', headers=headers, json={
        'name': name, 'type': type_, 'provider': 'OPENAI_COMPATIBLE', 'model': model,
        'baseUrl': 'http://model.test/v1', 'apiKey': 'sk-test',
        'contextWindow': 8192, 'maxToken': 512, 'configJson': {'dimension': 3},
    })
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/aigc/models', headers=headers)).json()['data']
    return next(item for item in listing if item['name'] == name)


def parse_sse(raw: str) -> list[dict]:
    events = []
    for block in raw.split('\n\n'):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith('data:') and line[5:].strip() != '[DONE]':
                events.append(json.loads(line[5:].strip()))
    return events


async def test_run_retrieves_indexed_segments_and_streams_references(rag_app):
    client, app = rag_app
    admin = await login(client, 'admin')
    alice = await login(client, 'alice')
    chat = await create_model(client, admin, '对话模型', 'CHAT', 'test-chat')
    embed = await create_model(client, admin, '向量模型', 'EMBEDDINGS', 'test-embed')

    created = await client.post('/api/v1/aigc/knowledges', headers=alice, json={
        'name': 'RAG 知识库', 'visibility': 'PRIVATE', 'vectorModelId': embed['id'],
        'maxResults': 5, 'minScore': 0.0,
    })
    assert created.status_code == 200, created.text
    knowledge_id = (await client.get(
        '/api/v1/aigc/knowledges', headers=alice,
    )).json()['data'][0]['id']

    document = await client.post('/api/v1/aigc/docs', headers=alice, json={
        'knowledgeId': knowledge_id, 'name': 'notes.txt', 'type': 'TEXT',
        'content': 'alpha one',
    })
    assert document.status_code == 200, document.text
    document_id = document.json()['data']['id']

    upstream = Upstream()
    transport = httpx.MockTransport(upstream)
    app.state.job_dispatcher.client_factory = lambda: httpx.AsyncClient(transport=transport)

    indexed = await client.post(
        f'/api/v1/core/knowledges/{knowledge_id}/index', headers=alice,
        json={'docsIds': [document_id], 'chunkSize': 200, 'overlapSize': 0},
    )
    assert indexed.status_code == 200, indexed.text
    assert indexed.json()['data']['taskStatus'] == 'PENDING'
    await app.state.job_dispatcher.drain()

    status = (await client.get(
        f'/api/v1/core/knowledges/{knowledge_id}/index-status', headers=alice,
    )).json()['data']
    assert status['finished'] is True
    assert status['completedCount'] == 1
    assert upstream.embed_requests, 'indexing must have called the embeddings upstream'

    agent = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': 'RAG 助手', 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'reasoningModelId': chat['id'], 'knowledgeIds': [knowledge_id],
    })
    assert agent.status_code == 200, agent.text
    agent_id = (await client.get('/api/v1/aigc/agents', headers=alice)).json()['data'][0]['id']

    app.state.run_service.client_factory = lambda: httpx.AsyncClient(transport=transport)
    response = await client.post('/api/v1/chat/completions', headers=alice, json={
        'agentId': agent_id, 'stream': True,
        'messages': [{'role': 'user', 'content': 'alpha 是什么'}],
    })
    assert response.status_code == 200, response.text
    events = parse_sse(response.text)
    rag_events = [
        item['choices'][0]['delta']['event'] for item in events
        if item.get('choices') and 'event' in item['choices'][0].get('delta', {})
        and item['choices'][0]['delta']['event'].get('name') == 'rag.retrieved'
    ]
    assert len(rag_events) == 1
    event = rag_events[0]
    assert event['status'] == 'completed' and event['type'] == 'rag'
    item = event['items'][0]
    assert item['knowledgeId'] == knowledge_id
    assert item['docsId'] == document_id
    assert item['content'] == 'alpha one'
    assert item['score'] == pytest.approx(1.0)
    assert item['metadata']['contentRevision'] == 1

    # The retrieved text was actually given to the model, not just streamed to the client.
    sent = upstream.chat_requests[-1]['messages']
    assert any('alpha one' in message['content'] for message in sent)

    # A retrieval query embedding happened at run time as well.
    assert any(request['input'] == ['alpha 是什么'] for request in upstream.embed_requests)
