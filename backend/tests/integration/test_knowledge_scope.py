"""Knowledge scope, document parsing and immediate segment invalidation.

Knowledge bases follow the same policy entry point as agents: PRIVATE is owner-only,
ORG is readable/usable by the whole organization but writable only by the owner. A run
re-checks the current scope, so flipping a shared base to PRIVATE blocks new runs.
"""

import secrets

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, update

from app.auth.entities import User
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base
from app.knowledge.entities import KnowledgeDocument, KnowledgeSegment
from app.main import create_app
from app.settings import Settings

PASSWORD = secrets.token_urlsafe(20)


@pytest.fixture
async def knowledge_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "knowledge.db"}',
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
            for username in ('alice', 'bob'):
                db.add(User(organization_id='org_default', username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test'
        ) as client:
            yield client, database, settings


async def login(client, username):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    return {'Authorization': response.json()['data']['tokenValue']}


async def create_knowledge(client, headers, name, visibility='PRIVATE'):
    response = await client.post(
        '/api/v1/aigc/knowledges', headers=headers,
        json={'name': name, 'visibility': visibility},
    )
    assert response.status_code == 200, response.text
    listing = (await client.get('/api/v1/aigc/knowledges', headers=headers)).json()['data']
    return next(item for item in listing if item['name'] == name)


async def upload_doc(client, headers, knowledge_id, name='notes.txt', content=b'hello'):
    response = await client.post(
        '/api/v1/aigc/docs/upload', headers=headers,
        data={'knowledgeId': knowledge_id, 'name': name, 'enabled': 'true'},
        files={'file': (name, content, 'text/plain')},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def docs_of(client, headers, knowledge_id):
    response = await client.get(
        '/api/v1/aigc/docs', headers=headers, params={'knowledgeId': knowledge_id},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def segments_of(client, headers, knowledge_id, docs_id):
    response = await client.get(
        f'/api/v1/core/knowledges/{knowledge_id}/segments', headers=headers,
        params={'docsId': docs_id},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']


async def index(client, headers, knowledge_id, docs_ids=None):
    return await client.post(
        f'/api/v1/core/knowledges/{knowledge_id}/index', headers=headers,
        json={'docsIds': docs_ids or [], 'chunkSize': 40, 'overlapSize': 5},
    )


async def test_private_knowledge_is_invisible_and_unusable_by_others(knowledge_app):
    client, _, _ = knowledge_app
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    kb = await create_knowledge(client, alice, 'Alice 私有库')
    assert kb['visibility'] == 'PRIVATE'

    listing = (await client.get('/api/v1/aigc/knowledges', headers=bob)).json()['data']
    assert kb['id'] not in {item['id'] for item in listing}
    detail = await client.get(f'/api/v1/aigc/knowledges/{kb["id"]}', headers=bob)
    assert detail.status_code == 403 and detail.json()['code'] == 'AUTH_403'
    assert (await client.put(
        f'/api/v1/aigc/knowledges/{kb["id"]}', headers=bob, json={'name': 'x'},
    )).status_code == 403
    assert (await client.delete(
        f'/api/v1/aigc/knowledges/{kb["id"]}', headers=bob,
    )).status_code == 403

    upload = await client.post(
        '/api/v1/aigc/docs/upload', headers=bob,
        data={'knowledgeId': kb['id'], 'name': 'x.txt'},
        files={'file': ('x.txt', b'bob', 'text/plain')},
    )
    assert upload.status_code == 403

    doc = await upload_doc(client, alice, kb['id'], content='Alice 的内容'.encode())
    preview = await client.post(
        f'/api/v1/core/knowledges/{kb["id"]}/parse-preview', headers=bob,
        json={'docsIds': [doc['id']]},
    )
    assert preview.status_code == 403
    assert (await client.get(
        f'/api/v1/core/knowledges/{kb["id"]}/segments', headers=bob,
        params={'docsId': doc['id']},
    )).status_code == 403
    assert (await index(client, bob, kb['id'], [doc['id']])).status_code == 403


async def test_org_knowledge_is_readable_but_owner_only_write(knowledge_app):
    client, _, _ = knowledge_app
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    kb = await create_knowledge(client, alice, '组织共享库', visibility='ORG')
    listing = (await client.get('/api/v1/aigc/knowledges', headers=bob)).json()['data']
    assert kb['id'] in {item['id'] for item in listing}
    detail = await client.get(f'/api/v1/aigc/knowledges/{kb["id"]}', headers=bob)
    assert detail.status_code == 200
    assert (await client.put(
        f'/api/v1/aigc/knowledges/{kb["id"]}', headers=bob, json={'name': 'x'},
    )).status_code == 403
    upload = await client.post(
        '/api/v1/aigc/docs/upload', headers=bob,
        data={'knowledgeId': kb['id'], 'name': 'x.txt'},
        files={'file': ('x.txt', b'bob', 'text/plain')},
    )
    assert upload.status_code == 403


async def test_org_to_private_blocks_new_runs_without_affecting_owner(knowledge_app):
    client, _, _ = knowledge_app
    alice = await login(client, 'alice')
    bob = await login(client, 'bob')

    kb = await create_knowledge(client, alice, '共享转私有', visibility='ORG')
    agent = await client.post('/api/v1/aigc/agents', headers=alice, json={
        'agentName': '共享智能体', 'status': 'ENABLED', 'visibility': 'ORG',
        'knowledgeIds': [kb['id']],
    })
    assert agent.status_code == 200, agent.text
    agent_id = (await client.get(
        '/api/v1/aigc/agents', headers=alice,
    )).json()['data'][0]['id']

    run_body = {'agentId': agent_id, 'messages': [{'role': 'user', 'content': 'hi'}]}
    before = await client.post('/api/v1/chat/completions', headers=bob, json=run_body)
    # Bob may use the ORG agent; the run stops only because no model is configured.
    assert before.status_code == 400
    assert before.json()['code'] == 'AGENT_MODEL_NOT_CONFIGURED'

    update_response = await client.put(
        f'/api/v1/aigc/knowledges/{kb["id"]}', headers=alice,
        json={'visibility': 'PRIVATE'},
    )
    assert update_response.status_code == 200, update_response.text

    after = await client.post('/api/v1/chat/completions', headers=bob, json=run_body)
    assert after.status_code == 403
    assert after.json()['code'] == 'AGENT_KB_DENIED'

    owner = await client.post('/api/v1/chat/completions', headers=alice, json=run_body)
    assert owner.status_code == 400
    assert owner.json()['code'] == 'AGENT_MODEL_NOT_CONFIGURED'


async def test_index_segments_and_edit_invalidates_immediately(knowledge_app):
    client, database, _ = knowledge_app
    alice = await login(client, 'alice')

    kb = await create_knowledge(client, alice, '分段库')
    content = ('第一段内容。' * 8 + '\n\n' + '第二段内容。' * 8).encode()
    doc = await upload_doc(client, alice, kb['id'], 'notes.txt', content)
    assert doc['enabled'] is True
    assert doc['embedStatus'] == 'pending'

    result = await index(client, alice, kb['id'], [doc['id']])
    assert result.status_code == 200, result.text
    payload = result.json()['data']
    assert payload['docsCount'] == 1
    assert payload['failedCount'] == 0
    assert payload['segmentCount'] >= 2
    # Segmentation is real work; vectorization is a later stage and must not claim success.
    assert payload['taskStatus'] == 'PENDING'

    segments = await segments_of(client, alice, kb['id'], doc['id'])
    assert len(segments) == payload['segmentCount']
    assert all(segment['contentRevision'] == 1 for segment in segments)
    assert all(segment['enabled'] is True for segment in segments)

    status = (await client.get(
        f'/api/v1/core/knowledges/{kb["id"]}/index-status', headers=alice,
    )).json()['data']
    assert status['finished'] is False
    assert status['pendingCount'] == 1
    assert status['docs'][0]['segmentCount'] == len(segments)

    # Simulate a completed embedding, then edit one segment: the edit must invalidate it.
    async with database.sessions.begin() as db:
        await db.execute(update(KnowledgeSegment).where(
            KnowledgeSegment.document_id == doc['id'],
        ).values(index_hash='old-vector', status=1))
        await db.execute(update(KnowledgeDocument).where(
            KnowledgeDocument.id == doc['id'],
        ).values(embed_status='completed', indexing_status=1))

    segment = segments[0]
    edited = await client.put(
        f'/api/v1/core/knowledges/{kb["id"]}/segments/{segment["id"]}', headers=alice,
        json={'content': '改写后的内容'},
    )
    assert edited.status_code == 200, edited.text
    refreshed = await segments_of(client, alice, kb['id'], doc['id'])
    changed = next(item for item in refreshed if item['id'] == segment['id'])
    assert changed['content'] == '改写后的内容'
    assert changed['contentRevision'] == 2
    assert changed['indexHash'] is None
    assert changed['status'] == 0
    assert (await docs_of(client, alice, kb['id']))[0]['embedStatus'] == 'pending'

    disabled = await client.put(
        f'/api/v1/core/knowledges/{kb["id"]}/segments/{segment["id"]}/enabled',
        headers=alice, json={'enabled': False},
    )
    assert disabled.status_code == 200
    refreshed = await segments_of(client, alice, kb['id'], doc['id'])
    assert next(item for item in refreshed if item['id'] == segment['id'])['enabled'] is False

    doc_disabled = await client.put(
        f'/api/v1/aigc/docs/{doc["id"]}', headers=alice, json={'enabled': False},
    )
    assert doc_disabled.status_code == 200
    assert (await docs_of(client, alice, kb['id']))[0]['enabled'] is False

    removed = await client.delete(f'/api/v1/aigc/docs/{doc["id"]}', headers=alice)
    assert removed.status_code == 200
    assert await docs_of(client, alice, kb['id']) == []
    assert await segments_of(client, alice, kb['id'], doc['id']) == []


async def test_parse_preview_reports_parser_and_rejects_textless_or_corrupt(knowledge_app):
    client, database, _ = knowledge_app
    alice = await login(client, 'alice')
    kb = await create_knowledge(client, alice, '预览库')

    markdown = await upload_doc(
        client, alice, kb['id'], 'guide.md',
        '# 指南\n\n第一段\n\n## 小节\n\n第二段'.encode(),
    )
    preview = await client.post(
        f'/api/v1/core/knowledges/{kb["id"]}/parse-preview', headers=alice,
        json={'docsIds': [markdown['id']], 'chunkSize': 50},
    )
    assert preview.status_code == 200, preview.text
    doc_preview = preview.json()['data']['docs'][0]
    assert doc_preview['parserName'] == 'builtin-markdown'
    assert doc_preview['chunkCount'] >= 2
    assert doc_preview['chunks']

    scanned = await upload_doc(client, alice, kb['id'], 'scan.pdf', b'%PDF-1.4 broken')
    failed = await index(client, alice, kb['id'], [scanned['id']])
    assert failed.status_code == 200, failed.text
    assert failed.json()['data']['failedCount'] == 1
    docs = await docs_of(client, alice, kb['id'])
    failed_doc = next(item for item in docs if item['id'] == scanned['id'])
    assert failed_doc['embedStatus'] == 'failed'
    assert failed_doc['embedError']
    assert failed_doc['segmentCount'] == 0

    async with database.sessions.begin() as db:
        stored = await db.scalar(select(KnowledgeSegment).where(
            KnowledgeSegment.document_id == scanned['id'],
        ))
    assert stored is None

    bad_preview = await client.post(
        f'/api/v1/core/knowledges/{kb["id"]}/parse-preview', headers=alice,
        json={'docsIds': [scanned['id']]},
    )
    assert bad_preview.status_code == 400
    assert bad_preview.json()['code'] in {'DOC_PARSE_FAILED', 'DOC_NO_TEXT'}
