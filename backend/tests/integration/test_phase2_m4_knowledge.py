"""M4 / WS5 acceptance: profiles, OCR fallback, hybrid retrieval and reparse fencing.

The vector channel is a deterministic fake embedder, the keyword channel runs the
SQLite lexical adapter (explicitly *not* a PostgreSQL full-text measurement; that is
measured separately against the docker Postgres), and every external parser/OCR/reranker
is exercised through its unconfigured failure path or a monkeypatched adapter. No network
is touched and no result is faked.
"""

import hashlib
import io
import json
import secrets
from dataclasses import dataclass

import httpx
import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select

import app.files.entities  # noqa: F401  aigc_docs.oss_id references aigc_oss
from app.api.errors import PlatformError
from app.auth.entities import Organization, User, now_ms
from app.auth.principal import Principal
from app.auth.seed import seed
from app.auth.service import hash_password
from app.db import Base, Database
from app.files.entities import StoredFile
from app.files.storage import LocalStorage
from app.jobs.dispatch import JobDispatcher
from app.jobs.entities import Job
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.hybrid import keyword_search, sync_document_search
from app.knowledge.indexing import IndexingService, enqueue_index
from app.knowledge.ingest import enqueue_dirty_reparses
from app.knowledge.ocr import OcrResult
from app.knowledge.parsers import ParsedBlock
from app.knowledge.reparse import REPARSE_JOB_KIND, ReparseJobHandler
from app.knowledge.retrieval import RetrievalRequest, RetrievalService
from app.knowledge.schemas import IndexInput
from app.knowledge.service import KnowledgeService
from app.main import create_app
from app.models.entities import Model
from app.models.types import EmbeddingBatch
from app.settings import Settings

ORG = 'org_default'
PASSWORD = secrets.token_urlsafe(20)
ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset(),
)
BOB = Principal(
    kind='USER', subject_id='bob', organization_id=ORG, user_id='bob',
    permissions=frozenset(),
)


def vector_for(text: str) -> tuple[float, float, float]:
    # Deliberately exact so a keyword-only segment (vector orthogonal to the query) is
    # filtered by the ``score <= 0`` guard instead of accidentally scoring positive.
    if text == 'alpha' or 'VECALPHA' in text:
        return (1.0, 0.0, 0.0)
    if text == 'beta' or 'VECBETA' in text:
        return (0.0, 1.0, 0.0)
    return (0.0, 0.0, 1.0)


class FakeEmbedder:
    async def embed(self, texts):
        return EmbeddingBatch(
            model_fingerprint='OPENAI:test-embed',
            dimension=3,
            vectors=tuple(vector_for(text) for text in texts),
        )


async def fake_adapter(db, model, client):
    return FakeEmbedder()


def blank_pdf() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


# -- DB-level fixture ----------------------------------------------------------------


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m4.db"}',
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        for user_id in ('alice', 'bob'):
            session.add(User(id=user_id, organization_id=ORG, username=user_id,
                             password_hash='x', status=1))
    storage = LocalStorage(tmp_path / 'files')
    yield db, settings, storage
    await db.close()


async def seed_knowledge(
    database, settings, *, knowledge_id, document_id, segments,
    retrieval_config=None, visibility='PRIVATE', owner_id='alice',
    document_content=None, ingestion_config=None,
):
    async with database.sessions.begin() as db:
        db.add(Model(
            id=f'{knowledge_id}-embed', organization_id=ORG, name='embedding',
            type='EMBEDDINGS', provider='OPENAI', model='test-embed',
            config_json='{"dimension": 3}',
        ))
        db.add(KnowledgeBase(
            id=knowledge_id, organization_id=ORG, owner_id=owner_id, name='知识库',
            visibility=visibility, vector_model_id=f'{knowledge_id}-embed',
            max_results=5, min_score=0.0, status=1,
            retrieval_config_json=retrieval_config,
        ))
        db.add(KnowledgeDocument(
            id=document_id, organization_id=ORG, knowledge_id=knowledge_id,
            owner_id=owner_id, name='notes.txt', enabled=True, embed_status='pending',
            content=document_content, ingestion_config=ingestion_config or '{}',
        ))
        for index, (segment_id, content) in enumerate(segments):
            db.add(KnowledgeSegment(
                id=segment_id, organization_id=ORG, knowledge_id=knowledge_id,
                document_id=document_id, name=f'片段 {index}', content=content,
                position=index, enabled=True, content_revision=1, status=0,
            ))
    return knowledge_id, document_id


async def sync_and_build(database, settings, knowledge_id, document_id):
    async with database.sessions.begin() as db:
        await sync_document_search(db, document_id)
    async with database.sessions.begin() as db:
        ref = await enqueue_index(db, ALICE, document_id)
    result = await IndexingService(
        settings, database, adapter_factory=fake_adapter,
    ).run_job(ref.job_id, 'worker')
    assert result is not None and result.status == 'succeeded'
    return ref.generation_id


async def attach_file(database, storage, *, document_id, filename, data,
                      owner_id='alice'):
    object_key = storage.new_object_key(filename)
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / object_key).write_bytes(data)
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    async with database.sessions.begin() as db:
        db.add(StoredFile(
            id=f'oss-{document_id}', organization_id=ORG, owner_id=owner_id,
            purpose='KNOWLEDGE', object_key=object_key, original_filename=filename,
            media_type='application/octet-stream', size=len(data),
            sha256=hashlib.sha256(data).hexdigest(), ext=ext,
        ))
        await db.flush()
        document = await db.get(KnowledgeDocument, document_id)
        document.oss_id = f'oss-{document_id}'
    return object_key


# -- hybrid retrieval ----------------------------------------------------------------


async def test_hybrid_fuses_authorized_channels_with_rrf(database):
    db, settings, storage = database
    config = json.dumps({
        'profile': 'HYBRID_REQUIRED', 'topK': 5, 'rrfK': 60,
        'reranker': {'mode': 'OFF', 'modelId': None},
    })
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-hybrid', document_id='doc-hybrid',
        retrieval_config=config,
        segments=[
            ('a-both', 'alpha VECALPHA'),
            ('b-vector-only', 'VECALPHA only'),
            ('c-keyword-only', 'alpha only'),
        ],
    )
    await sync_and_build(db, settings, kb, doc)

    hits = await RetrievalService(
        settings, db, adapter_factory=fake_adapter,
    ).retrieve(RetrievalRequest(
        principal=ALICE, knowledge_ids=[kb], query='alpha', top_k=10,
    ))
    assert [hit.segment_id for hit in hits] == [
        'a-both', 'b-vector-only', 'c-keyword-only',
    ]
    assert [hit.retrieval_source for hit in hits] == ['hybrid', 'vector', 'keyword']
    assert hits[0].rrf_score == pytest.approx(2 / 61)
    assert hits[1].rrf_score == pytest.approx(1 / 62)
    assert hits[2].rrf_score == pytest.approx(1 / 62)
    assert hits[0].keyword_engine == 'sqlite-lexical'
    reference = hits[0].reference()
    assert reference['retrievalSource'] == 'hybrid'
    assert reference['metadata']['keywordEngine'] == 'sqlite-lexical'
    assert reference['metadata']['rrfScore'] == pytest.approx(2 / 61)


async def test_keyword_channel_filters_by_authorization(database):
    db, settings, storage = database
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-kw', document_id='doc-kw',
        segments=[('s0', 'alpha text')],
    )
    await sync_and_build(db, settings, kb, doc)
    async with db.sessions() as session:
        alice = await keyword_search(session, ALICE, [kb], 'alpha', 10)
        bob = await keyword_search(session, BOB, [kb], 'alpha', 10)
    assert [hit.segment_id for hit in alice.hits] == ['s0']
    assert alice.engine == 'sqlite-lexical'
    assert bob.hits == []


async def test_hybrid_required_fails_without_vector_channel(database):
    db, settings, storage = database
    config = json.dumps({
        'profile': 'HYBRID_REQUIRED', 'topK': 5, 'rrfK': 60,
        'reranker': {'mode': 'OFF'},
    })
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-novec', document_id='doc-novec',
        segments=[('s0', 'alpha text')], retrieval_config=config,
    )
    # No index generation is built, so the required vector channel is unavailable.
    with pytest.raises(PlatformError) as err:
        await RetrievalService(
            settings, db, adapter_factory=fake_adapter,
        ).retrieve(RetrievalRequest(
            principal=ALICE, knowledge_ids=[kb], query='alpha',
        ))
    assert err.value.code == 'RETRIEVAL_CHANNEL_UNAVAILABLE'
    assert err.value.http_status == 503


async def test_hybrid_degraded_drops_keyword_and_emits_event(database, monkeypatch):
    db, settings, storage = database
    config = json.dumps({
        'profile': 'HYBRID_DEGRADED', 'topK': 5, 'rrfK': 60,
        'reranker': {'mode': 'OFF'},
    })
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-deg', document_id='doc-deg',
        segments=[('s0', 'alpha VECALPHA')], retrieval_config=config,
    )
    await sync_and_build(db, settings, kb, doc)

    events = []

    async def sink(kind, payload):
        events.append((kind, payload))

    async def boom(*args, **kwargs):
        raise RuntimeError('keyword down')

    monkeypatch.setattr('app.knowledge.retrieval.keyword_search', boom)
    hits = await RetrievalService(
        settings, db, adapter_factory=fake_adapter, event_sink=sink,
    ).retrieve(RetrievalRequest(
        principal=ALICE, knowledge_ids=[kb], query='alpha', top_k=5,
    ))
    assert [hit.segment_id for hit in hits] == ['s0']
    assert hits[0].retrieval_source == 'vector'
    assert events and events[0][0] == 'retrieval.degraded'
    assert events[0][1]['channel'] == 'keyword'
    assert events[0][1]['profile'] == 'HYBRID_DEGRADED'


async def test_hybrid_required_fails_when_keyword_breaks(database, monkeypatch):
    db, settings, storage = database
    config = json.dumps({
        'profile': 'HYBRID_REQUIRED', 'topK': 5, 'rrfK': 60,
        'reranker': {'mode': 'OFF'},
    })
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-hreq', document_id='doc-hreq',
        segments=[('s0', 'alpha VECALPHA')], retrieval_config=config,
    )
    await sync_and_build(db, settings, kb, doc)

    async def boom(*args, **kwargs):
        raise PlatformError('RETRIEVAL_CHANNEL_UNAVAILABLE', 'down', 503)

    monkeypatch.setattr('app.knowledge.retrieval.keyword_search', boom)
    with pytest.raises(PlatformError) as err:
        await RetrievalService(
            settings, db, adapter_factory=fake_adapter,
        ).retrieve(RetrievalRequest(
            principal=ALICE, knowledge_ids=[kb], query='alpha',
        ))
    assert err.value.code == 'RETRIEVAL_CHANNEL_UNAVAILABLE'


async def test_reranker_required_raises_optional_degrades(database, monkeypatch):
    db, settings, storage = database
    base = {'profile': 'VECTOR_ONLY', 'topK': 5, 'rrfK': 60}
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-rr', document_id='doc-rr',
        segments=[('s0', 'alpha VECALPHA')],
        retrieval_config=json.dumps({**base, 'reranker': {'mode': 'REQUIRED'}}),
    )
    await sync_and_build(db, settings, kb, doc)

    async def boom(*args, **kwargs):
        raise PlatformError(
            'RETRIEVAL_RERANKER_NOT_CONFIGURED', '未配置重排序服务', 503,
        )

    monkeypatch.setattr('app.knowledge.retrieval.rerank', boom)
    with pytest.raises(PlatformError) as err:
        await RetrievalService(
            settings, db, adapter_factory=fake_adapter,
        ).retrieve(RetrievalRequest(
            principal=ALICE, knowledge_ids=[kb], query='alpha',
        ))
    assert err.value.code == 'RETRIEVAL_RERANKER_NOT_CONFIGURED'

    async with db.sessions.begin() as session:
        row = await session.get(KnowledgeBase, kb)
        row.retrieval_config_json = json.dumps({
            **base, 'reranker': {'mode': 'OPTIONAL'},
        })

    events = []

    async def sink(kind, payload):
        events.append((kind, payload))

    hits = await RetrievalService(
        settings, db, adapter_factory=fake_adapter, event_sink=sink,
    ).retrieve(RetrievalRequest(
        principal=ALICE, knowledge_ids=[kb], query='alpha',
    ))
    assert [hit.segment_id for hit in hits] == ['s0']
    assert any(
        kind == 'retrieval.degraded' and payload['channel'] == 'reranker'
        for kind, payload in events
    )


async def test_unknown_stored_retrieval_profile_is_rejected(database):
    db, settings, storage = database
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-bad', document_id='doc-bad',
        segments=[('s0', 'alpha text')],
    )
    async with db.sessions.begin() as session:
        row = await session.get(KnowledgeBase, kb)
        row.retrieval_config_json = json.dumps({'profile': 'NOPE'})
    with pytest.raises(PlatformError) as err:
        await RetrievalService(
            settings, db, adapter_factory=fake_adapter,
        ).retrieve(RetrievalRequest(
            principal=ALICE, knowledge_ids=[kb], query='alpha',
        ))
    assert err.value.code == 'RETRIEVAL_PROFILE_UNSUPPORTED'


# -- dirty document reconciliation and generations -----------------------------------


async def test_dirty_document_reparse_keeps_generation_fence(database):
    db, settings, storage = database
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-dirty', document_id='doc-dirty',
        segments=[('s0', 'alpha one')], document_content='alpha one',
    )
    first_generation = await sync_and_build(db, settings, kb, doc)
    async with db.sessions.begin() as session:
        row = await session.get(KnowledgeDocument, doc)
        row.last_parsed_fingerprint = 'stale'

    async with db.sessions.begin() as session:
        job_ids = await enqueue_dirty_reparses(session, settings, limit=10)
    assert job_ids

    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(
        REPARSE_JOB_KIND, ReparseJobHandler(settings, db, storage, schedule=None),
    )
    status = await dispatcher.run_job(job_ids[0], 'worker')
    assert status == 'handled'

    async with db.sessions() as session:
        document = await session.get(KnowledgeDocument, doc)
        first = await session.get(IndexGeneration, first_generation)
        queued_index = list(await session.scalars(select(Job.id).where(
            Job.kind == 'knowledge.index', Job.status == 'queued',
        )))
    # Reparse only queued a new generation; it never activated vectors itself.
    assert first.status == 'active'
    assert document.active_generation_id == first_generation
    assert len(queued_index) == 1

    result = await IndexingService(
        settings, db, adapter_factory=fake_adapter,
    ).run_job(queued_index[0], 'worker')
    assert result is not None and result.status == 'succeeded'

    async with db.sessions() as session:
        document = await session.get(KnowledgeDocument, doc)
        first = await session.get(IndexGeneration, first_generation)
    assert document.active_generation_id != first_generation
    assert first.status == 'retired'


async def test_reparse_failure_marks_document_failed(database):
    db, settings, storage = database
    # The stored profile requests MinerU, which has no configured service address, so the
    # reparse must surface a visible FAILED instead of an empty success.
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-mineru', document_id='doc-mineru',
        segments=[], ingestion_config=json.dumps({
            'parserProfile': 'MINERU', 'ocrProfile': 'NONE',
        }),
    )
    async with db.sessions.begin() as session:
        row = await session.get(KnowledgeDocument, doc)
        row.parser_fingerprint = 'stale'
        row.last_parsed_fingerprint = 'stale'
    await attach_file(db, storage, document_id=doc, filename='scan.pdf',
                      data=blank_pdf())

    async with db.sessions.begin() as session:
        job_ids = await enqueue_dirty_reparses(session, settings, limit=10)
    assert job_ids

    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(
        REPARSE_JOB_KIND, ReparseJobHandler(settings, db, storage, schedule=None),
    )
    status = await dispatcher.run_job(job_ids[0], 'worker')
    assert status == 'handled'

    async with db.sessions() as session:
        document = await session.get(KnowledgeDocument, doc)
        job = await session.get(Job, job_ids[0])
    assert document.embed_status == 'failed'
    assert 'MinerU' in (document.embed_error or '')
    assert job.status == 'failed'


# -- OCR fallback and plain-text path ------------------------------------------------


async def test_scanned_pdf_ocr_fallback_becomes_a_citation(database, monkeypatch):
    db, settings, storage = database
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-ocr', document_id='doc-ocr', segments=[],
        document_content=None,
        ingestion_config=json.dumps({
            'parserProfile': 'BUILTIN', 'ocrProfile': 'REMOTE_OCR_V1',
        }),
    )
    await attach_file(db, storage, document_id=doc, filename='scan.pdf',
                      data=blank_pdf())

    calls = []

    async def fake_ocr(settings, *, profile, data, filename, options=None,
                       client_factory=None):
        calls.append(profile)
        text = 'alpha VECALPHA scanned'
        return OcrResult(
            text=text,
            blocks=[ParsedBlock(text=text, source={'ocr': True})],
            engine='REMOTE_OCR_V1',
        )

    monkeypatch.setattr('app.knowledge.ingest.run_ocr', fake_ocr)

    service = KnowledgeService(settings, storage)
    async with db.sessions.begin() as session:
        knowledge = await session.get(KnowledgeBase, kb)
        result = await service.index(
            session, ALICE, knowledge.id,
            IndexInput(docs_ids=[doc], chunk_size=100, overlap_size=0),
        )
    assert calls == ['REMOTE_OCR_V1']
    assert result['failedCount'] == 0
    assert result['submittedCount'] == 1
    assert result['jobIds']

    build = await IndexingService(
        settings, db, adapter_factory=fake_adapter,
    ).run_job(result['jobIds'][0], 'worker')
    assert build is not None and build.status == 'succeeded'

    hits = await RetrievalService(
        settings, db, adapter_factory=fake_adapter,
    ).retrieve(RetrievalRequest(
        principal=ALICE, knowledge_ids=[kb], query='alpha', top_k=3,
    ))
    assert hits
    assert 'scanned' in hits[0].content
    reference = hits[0].reference()
    assert reference['retrievalSource'] == 'vector'


async def test_plain_text_path_does_not_call_ocr(database, monkeypatch):
    db, settings, storage = database
    kb, doc = await seed_knowledge(
        db, settings, knowledge_id='kb-plain', document_id='doc-plain',
        segments=[], document_content='alpha plain text',
        ingestion_config=json.dumps({
            'parserProfile': 'BUILTIN', 'ocrProfile': 'REMOTE_OCR_V1',
        }),
    )

    calls = []

    async def fake_ocr(*args, **kwargs):
        calls.append(1)
        raise AssertionError('OCR must not run when the file has a text layer')

    monkeypatch.setattr('app.knowledge.ingest.run_ocr', fake_ocr)

    service = KnowledgeService(settings, storage)
    async with db.sessions.begin() as session:
        knowledge = await session.get(KnowledgeBase, kb)
        result = await service.index(
            session, ALICE, knowledge.id, IndexInput(docs_ids=[doc]),
        )
    assert calls == []
    assert result['failedCount'] == 0
    assert result['submittedCount'] == 1


# -- HTTP surface: retrieval config, reparse validation, job visibility ---------------


@dataclass
class HttpApp:
    client: httpx.AsyncClient
    database: object
    settings: Settings
    app: object
    alice: dict
    bob: dict
    kb1: str
    kb2: str
    doc1: str
    doc2: str
    job1: str
    job2: str
    key_kb1: str
    key_kb2: str


async def login(client: httpx.AsyncClient, username: str):
    response = await client.post('/api/v1/auth/login', json={
        'username': username, 'password': PASSWORD,
    })
    assert response.status_code == 200, response.text
    token = response.json()['data']['tokenValue']
    return {'Authorization': token}


async def _create_knowledge(client, headers, name):
    response = await client.post(
        '/api/v1/aigc/knowledges', headers=headers, json={'name': name},
    )
    assert response.status_code == 200, response.text
    listed = (await client.get(
        '/api/v1/aigc/knowledges', headers=headers,
    )).json()['data']
    return next(item for item in listed if item['name'] == name)['id']


async def _create_doc(client, headers, knowledge_id, name, content):
    response = await client.post('/api/v1/aigc/docs', headers=headers, json={
        'knowledgeId': knowledge_id, 'name': name, 'content': content,
    })
    assert response.status_code == 200, response.text
    return response.json()['data']['id']


async def _queue_reparse(client, headers, doc_id):
    response = await client.post(
        f'/api/v1/aigc/docs/{doc_id}/reparse', headers=headers, json={},
    )
    assert response.status_code == 200, response.text
    return response.json()['data']['jobId']


async def _agent_key(client, headers, agent_name, knowledge_id):
    created = await client.post('/api/v1/aigc/agents', headers=headers, json={
        'agentName': agent_name, 'status': 'ENABLED', 'visibility': 'PRIVATE',
        'knowledgeIds': [knowledge_id],
    })
    assert created.status_code == 200, created.text
    agents = (await client.get('/api/v1/aigc/agents', headers=headers)).json()['data']
    agent_id = next(a for a in agents if a['agentName'] == agent_name)['id']
    key = await client.post(
        f'/api/v1/aigc/agents/{agent_id}/api-keys', headers=headers,
        json={'name': 'jobs'},
    )
    assert key.status_code == 200, key.text
    return key.json()['data']['apiKey']


@pytest.fixture
async def m4_app(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "m4-http.db"}',
        bootstrap_admin_password=SecretStr(PASSWORD),
        encryption_master_key=SecretStr(Fernet.generate_key().decode()),
        file_root=tmp_path / 'files',
        jobs_inline_worker=False,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            for username in ('alice', 'bob'):
                db.add(User(organization_id=ORG, username=username, status=1,
                            password_hash=hash_password(PASSWORD)))
            db.add(Organization(id='org_other', name='Other'))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            alice = await login(client, 'alice')
            bob = await login(client, 'bob')
            kb1 = await _create_knowledge(client, alice, '知识库一')
            kb2 = await _create_knowledge(client, alice, '知识库二')
            doc1 = await _create_doc(client, alice, kb1, 'a.txt', 'alpha plain text')
            doc2 = await _create_doc(client, alice, kb2, 'b.txt', 'beta plain text')
            job1 = await _queue_reparse(client, alice, doc1)
            job2 = await _queue_reparse(client, alice, doc2)
            key_kb1 = await _agent_key(client, alice, 'KB1助手', kb1)
            key_kb2 = await _agent_key(client, alice, 'KB2助手', kb2)
            yield HttpApp(client, database, settings, app, alice, bob, kb1, kb2,
                          doc1, doc2, job1, job2, key_kb1, key_kb2)


async def test_retrieval_config_round_trips_and_rejects_bad_values(m4_app):
    client = m4_app.client
    path = f'/api/v1/aigc/knowledge/{m4_app.kb1}/retrieval-config'

    saved = await client.put(path, headers=m4_app.alice, json={
        'profile': 'HYBRID_REQUIRED', 'topK': 8, 'rrfK': 42,
        'reranker': {'mode': 'OPTIONAL', 'modelId': 'm1'},
    })
    assert saved.status_code == 200, saved.text
    data = saved.json()['data']
    assert data['profile'] == 'HYBRID_REQUIRED'
    assert data['topK'] == 8
    assert data['rrfK'] == 42
    assert data['reranker'] == {'mode': 'OPTIONAL', 'modelId': 'm1'}

    fetched = await client.get(path, headers=m4_app.alice)
    assert fetched.status_code == 200
    assert fetched.json()['data'] == data

    bad_profile = await client.put(path, headers=m4_app.alice, json={
        'profile': 'BOGUS', 'topK': 5, 'rrfK': 60,
    })
    assert bad_profile.status_code == 400
    assert bad_profile.json()['code'] == 'RETRIEVAL_PROFILE_UNSUPPORTED'

    bad_topk = await client.put(path, headers=m4_app.alice, json={
        'profile': 'VECTOR_ONLY', 'topK': 0, 'rrfK': 60,
    })
    assert bad_topk.status_code == 400
    assert bad_topk.json()['code'] == 'COMMON_400'

    bad_rrf = await client.put(path, headers=m4_app.alice, json={
        'profile': 'VECTOR_ONLY', 'topK': 5, 'rrfK': 101,
    })
    assert bad_rrf.status_code == 400
    assert bad_rrf.json()['code'] == 'COMMON_400'

    bad_mode = await client.put(path, headers=m4_app.alice, json={
        'profile': 'VECTOR_ONLY', 'topK': 5, 'rrfK': 60,
        'reranker': {'mode': 'BOGUS'},
    })
    assert bad_mode.status_code == 400
    assert bad_mode.json()['code'] == 'RETRIEVAL_PROFILE_UNSUPPORTED'


async def test_reparse_validates_profiles_and_ocr_configuration(m4_app):
    client = m4_app.client
    doc = m4_app.doc1

    bad_parser = await client.post(
        f'/api/v1/aigc/docs/{doc}/reparse', headers=m4_app.alice,
        json={'parserProfile': 'BOGUS'},
    )
    assert bad_parser.status_code == 400
    assert bad_parser.json()['code'] == 'DOC_PARSER_UNSUPPORTED'

    bad_ocr = await client.post(
        f'/api/v1/aigc/docs/{doc}/reparse', headers=m4_app.alice,
        json={'ocrProfile': 'BOGUS'},
    )
    assert bad_ocr.status_code == 400
    assert bad_ocr.json()['code'] == 'DOC_OCR_PROFILE_UNSUPPORTED'

    paddle = await client.post(
        f'/api/v1/aigc/docs/{doc}/reparse', headers=m4_app.alice,
        json={'ocrProfile': 'PADDLEOCR_V1'},
    )
    assert paddle.status_code == 503
    assert paddle.json()['code'] == 'DOC_OCR_NOT_CONFIGURED'

    remote = await client.post(
        f'/api/v1/aigc/docs/{doc}/reparse', headers=m4_app.alice,
        json={'ocrProfile': 'REMOTE_OCR_V1'},
    )
    assert remote.status_code == 503
    assert remote.json()['code'] == 'DOC_OCR_NOT_CONFIGURED'

    queued = await client.post(
        f'/api/v1/aigc/docs/{doc}/reparse', headers=m4_app.alice,
        json={'parserProfile': 'BUILTIN', 'ocrProfile': 'NONE'},
    )
    assert queued.status_code == 200, queued.text
    assert queued.json()['data']['status'] == 'queued'
    assert queued.json()['data']['jobId']


async def test_job_status_authorizes_through_the_parent(m4_app):
    client = m4_app.client

    owner = await client.get(f'/api/v1/aigc/jobs/{m4_app.job1}', headers=m4_app.alice)
    assert owner.status_code == 200, owner.text
    assert owner.json()['data']['id'] == m4_app.job1

    # Another user cannot read a job that hangs off someone else's private knowledge.
    other = await client.get(f'/api/v1/aigc/jobs/{m4_app.job1}', headers=m4_app.bob)
    assert other.status_code == 404

    # An agent API key reads only jobs inside its granted knowledge ids.
    granted = await client.get(
        f'/api/v1/aigc/jobs/{m4_app.job1}',
        headers={'Authorization': f'Bearer {m4_app.key_kb1}'},
    )
    assert granted.status_code == 200, granted.text

    not_granted = await client.get(
        f'/api/v1/aigc/jobs/{m4_app.job2}',
        headers={'Authorization': f'Bearer {m4_app.key_kb1}'},
    )
    assert not_granted.status_code == 404

    async with m4_app.database.sessions.begin() as db:
        db.add(Job(
            id='job-cross', organization_id='org_other', kind='knowledge.reparse',
            status='queued', payload=json.dumps({'documentId': 'x'}),
            attempt=0, max_attempts=3, available_at=now_ms(), progress=0,
            creator='alice', updater='alice',
        ))
        db.add(Job(
            id='job-unknown', organization_id=ORG, kind='mystery.kind',
            status='queued', payload='{}', attempt=0, max_attempts=3,
            available_at=now_ms(), progress=0, creator='alice', updater='alice',
        ))
        db.add(Job(
            id='job-noparent', organization_id=ORG, kind='knowledge.reparse',
            status='queued', payload='{}', attempt=0, max_attempts=3,
            available_at=now_ms(), progress=0, creator='alice', updater='alice',
        ))
    for job_id in ('job-cross', 'job-unknown', 'job-noparent'):
        hidden = await client.get(
            f'/api/v1/aigc/jobs/{job_id}', headers=m4_app.alice,
        )
        assert hidden.status_code == 404, job_id
