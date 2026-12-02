"""Milvus REST v2 vector store contract against a controlled REST endpoint.

The tests pin collection creation (dimension + cosine index), write payloads, knowledge
filtering, revision/enabled hydration and error mapping. No Milvus server is contacted;
a real connection is recorded in docs/integration-matrix.md as pending configuration.
"""

import json

import httpx
import pytest

import app.files.entities  # noqa: F401  aigc_docs.oss_id references aigc_oss
from app.api.errors import PlatformError
from app.auth.entities import Organization, User
from app.db import Base, Database
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.milvus import MilvusVectorStore
from app.knowledge.pgvector import VectorStore
from app.knowledge.vectorstore import create_vector_store
from app.settings import Settings

ORG = 'org_default'
COLLECTION = 'idx_gen1'
DIMENSION = 3


def make_settings(**overrides) -> Settings:
    values = {
        '_env_file': None,
        'database_url': 'sqlite+aiosqlite:///:memory:',
        'vector_backend': 'MILVUS',
        'milvus_uri': 'http://milvus.test:19530',
        'milvus_token': 'milvus-token',
        'milvus_timeout_seconds': 10,
    }
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
async def database(tmp_path):
    settings = make_settings(
        database_url=f'sqlite+aiosqlite:///{tmp_path / "milvus.db"}',
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        session.add(User(
            id='alice', organization_id=ORG, username='alice', password_hash='x',
        ))
        await session.flush()
        session.add(KnowledgeBase(
            id='kb-1', organization_id=ORG, owner_id='alice', name='知识库',
            visibility='ORG', vector_model_id='embed-model', max_results=5,
            min_score=0.0, status=1,
        ))
        session.add(KnowledgeBase(
            id='kb-disabled', organization_id=ORG, owner_id='alice', name='停用库',
            visibility='ORG', vector_model_id='embed-model', max_results=5,
            min_score=0.0, status=0,
        ))
        await session.flush()
        session.add(KnowledgeDocument(
            id='doc-1', organization_id=ORG, knowledge_id='kb-1', owner_id='alice',
            name='notes.txt', enabled=True, embed_status='indexed',
        ))
        session.add(KnowledgeDocument(
            id='doc-disabled', organization_id=ORG, knowledge_id='kb-1', owner_id='alice',
            name='disabled.txt', enabled=False, embed_status='indexed',
        ))
        session.add(KnowledgeDocument(
            id='doc-2', organization_id=ORG, knowledge_id='kb-disabled', owner_id='alice',
            name='disabled-kb.txt', enabled=True, embed_status='indexed',
        ))
        await session.flush()
        rows = (
            ('seg-ok', 'kb-1', 'doc-1', 'alpha content', True, 2),
            ('seg-off', 'kb-1', 'doc-1', 'disabled content', False, 2),
            ('seg-rev', 'kb-1', 'doc-1', 'stale revision content', True, 3),
            ('seg-doc-off', 'kb-1', 'doc-disabled', 'disabled document content', True, 2),
            ('seg-kb-off', 'kb-disabled', 'doc-2', 'disabled knowledge content', True, 2),
        )
        for index, (segment_id, knowledge_id, document_id, content, enabled, revision) in enumerate(rows):
            session.add(KnowledgeSegment(
                id=segment_id, organization_id=ORG, knowledge_id=knowledge_id,
                document_id=document_id, name=f'片段 {index}', content=content,
                position=index, enabled=enabled, content_revision=revision, status=1,
            ))
        session.add(IndexGeneration(
            id='gen-1', organization_id=ORG, knowledge_id='kb-1', document_id='doc-1',
            embedding_model_id='embed-model', fingerprint='OPENAI:test-embed',
            dimension=DIMENSION, status='active', collection=COLLECTION,
        ))
    yield db, settings
    await db.close()


async def generation_of(database) -> IndexGeneration:
    _, settings = database
    async with database[0].sessions() as session:
        generation = await session.get(IndexGeneration, 'gen-1')
        assert generation is not None
        return generation


def client_factory(handler):
    return lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handler), timeout=5,
    )


async def test_clear_and_insert_create_generation_collection_with_cosine_index(database):
    db, settings = database
    generation = await generation_of(database)
    calls: list[tuple[str, dict, httpx.Headers]] = []

    def handler(incoming: httpx.Request) -> httpx.Response:
        body = json.loads(incoming.content) if incoming.content else {}
        calls.append((incoming.url.path, body, incoming.headers))
        if incoming.url.path.endswith('/collections/has'):
            return httpx.Response(200, json={'code': 0, 'data': {'has': False}})
        return httpx.Response(200, json={'code': 0, 'data': {}})

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    async with db.sessions.begin() as session:
        async with session.begin_nested():
            await store.clear()
            segment = await session.get(KnowledgeSegment, 'seg-ok')
            assert segment is not None
            await store.add_many([(segment, (0.1, 0.2, 0.3))])

    paths = [path for path, _, _ in calls]
    assert paths[:3] == [
        '/v2/vectordb/collections/has',
        '/v2/vectordb/collections/create',
        '/v2/vectordb/collections/load',
    ]
    assert paths[-1] == '/v2/vectordb/entities/insert'
    for _, _, headers in calls:
        assert headers['authorization'] == 'Bearer milvus-token'

    create = calls[1][1]
    assert create['collectionName'] == COLLECTION
    fields = {field['fieldName']: field for field in create['schema']['fields']}
    assert fields['segment_id']['isPrimary'] is True
    assert fields['embedding']['dataType'] == 'FloatVector'
    assert int(fields['embedding']['elementTypeParams']['dim']) == DIMENSION
    assert fields['knowledge_id']['dataType'] == 'VarChar'
    assert fields['content_revision']['dataType'] == 'Int64'
    assert create['indexParams'] == [{
        'fieldName': 'embedding',
        'indexName': 'embedding',
        'metricType': 'COSINE',
        'params': {'index_type': 'AUTOINDEX'},
    }]

    inserted = calls[-1][1]
    assert inserted['collectionName'] == COLLECTION
    assert inserted['data'] == [{
        'segment_id': 'seg-ok',
        'knowledge_id': 'kb-1',
        'document_id': 'doc-1',
        'content_revision': 2,
        'embedding': [0.1, 0.2, 0.3],
    }]


async def test_search_filters_by_knowledge_and_hydrates_only_live_revisions(database):
    db, settings = database
    generation = await generation_of(database)
    seen: dict = {}

    def handler(incoming: httpx.Request) -> httpx.Response:
        path = incoming.url.path
        body = json.loads(incoming.content)
        if path.endswith('/collections/has'):
            return httpx.Response(200, json={'code': 0, 'data': {'has': True}})
        if path.endswith('/collections/describe'):
            return httpx.Response(200, json={'code': 0, 'data': {
                'collectionName': COLLECTION,
                'fields': [
                    {'fieldName': 'segment_id', 'dataType': 'VarChar', 'isPrimary': True},
                    {'fieldName': 'embedding', 'dataType': 'FloatVector',
                     'elementTypeParams': {'dim': str(DIMENSION)}},
                ],
            }})
        seen['search'] = body
        return httpx.Response(200, json={'code': 0, 'data': [
            {'id': 'seg-ok', 'distance': 0.93, 'entity': {
                'segment_id': 'seg-ok', 'knowledge_id': 'kb-1',
                'document_id': 'doc-1', 'content_revision': 2,
            }},
            {'id': 'seg-off', 'distance': 0.91, 'entity': {
                'segment_id': 'seg-off', 'knowledge_id': 'kb-1',
                'document_id': 'doc-1', 'content_revision': 2,
            }},
            {'id': 'seg-rev', 'distance': 0.90, 'entity': {
                'segment_id': 'seg-rev', 'knowledge_id': 'kb-1',
                'document_id': 'doc-1', 'content_revision': 2,
            }},
            {'id': 'seg-doc-off', 'distance': 0.89, 'entity': {
                'segment_id': 'seg-doc-off', 'knowledge_id': 'kb-1',
                'document_id': 'doc-disabled', 'content_revision': 2,
            }},
            {'id': 'seg-kb-off', 'distance': 0.88, 'entity': {
                'segment_id': 'seg-kb-off', 'knowledge_id': 'kb-disabled',
                'document_id': 'doc-2', 'content_revision': 2,
            }},
        ]})

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    hits = await store.search((0.0, 0.0, 1.0), ['kb-1'], 5)

    assert [hit.segment_id for hit in hits] == ['seg-ok']
    hit = hits[0]
    assert hit.knowledge_name == '知识库'
    assert hit.document_name == 'notes.txt'
    assert hit.segment_name == '片段 0'
    assert hit.content == 'alpha content'
    assert hit.content_revision == 2
    assert hit.position == 0
    assert hit.score == pytest.approx(0.93)

    search = seen['search']
    assert search['collectionName'] == COLLECTION
    assert search['data'] == [[0.0, 0.0, 1.0]]
    assert search['annsField'] == 'embedding'
    assert search['filter'] == 'knowledge_id in ["kb-1"]'
    assert search['searchParams']['metricType'] == 'COSINE'
    assert set(search['outputFields']) == {
        'segment_id', 'knowledge_id', 'document_id', 'content_revision',
    }


async def test_dimension_mismatch_is_reported_before_searching(database):
    db, settings = database
    generation = await generation_of(database)

    def handler(incoming: httpx.Request) -> httpx.Response:
        if incoming.url.path.endswith('/collections/has'):
            return httpx.Response(200, json={'code': 0, 'data': {'has': True}})
        return httpx.Response(200, json={'code': 0, 'data': {
            'collectionName': COLLECTION,
            'fields': [
                {'fieldName': 'embedding', 'dataType': 'FloatVector',
                 'elementTypeParams': {'dim': 4}},
            ],
        }})

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    with pytest.raises(PlatformError) as error:
        await store.search((0.0, 0.0, 1.0), ['kb-1'], 5)

    assert error.value.code == 'KNOWLEDGE_VECTOR_DIMENSION_MISMATCH'


@pytest.mark.parametrize(('status', 'code'), [
    (401, 'KNOWLEDGE_VECTOR_AUTH_FAILED'),
    (403, 'KNOWLEDGE_VECTOR_AUTH_FAILED'),
    (429, 'KNOWLEDGE_VECTOR_RATE_LIMITED'),
    (500, 'KNOWLEDGE_VECTOR_UPSTREAM_ERROR'),
])
async def test_milvus_http_errors_are_mapped_without_echoing_upstream(
    database, status, code,
):
    db, settings = database
    generation = await generation_of(database)

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={'code': status, 'message': 'milvus-token'})

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    with pytest.raises(PlatformError) as error:
        await store.clear()

    assert error.value.code == code
    assert 'milvus-token' not in error.value.message


async def test_milvus_logical_error_code_is_not_treated_as_success(database):
    db, settings = database
    generation = await generation_of(database)

    def handler(incoming: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={'code': 1100, 'message': 'collection not found'})

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    with pytest.raises(PlatformError) as error:
        await store.clear()
    assert error.value.code == 'KNOWLEDGE_VECTOR_UPSTREAM_ERROR'


async def test_milvus_timeout_and_missing_uri_are_explicit(database):
    db, settings = database
    generation = await generation_of(database)

    def handler(incoming: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout('slow', request=incoming)

    store = MilvusVectorStore(
        db, generation, settings, client_factory=client_factory(handler),
    )
    with pytest.raises(PlatformError) as error:
        await store.clear()
    assert error.value.code == 'KNOWLEDGE_VECTOR_TIMEOUT'
    assert error.value.http_status == 504

    unconfigured = MilvusVectorStore(
        db, generation, make_settings(milvus_uri=''),
        client_factory=client_factory(handler),
    )
    with pytest.raises(PlatformError) as error:
        await unconfigured.clear()
    assert error.value.code == 'KNOWLEDGE_VECTOR_NOT_CONFIGURED'


async def test_vector_store_factory_selects_the_configured_backend(database):
    db, settings = database
    generation = await generation_of(database)
    async with db.sessions() as session:
        assert isinstance(
            create_vector_store(make_settings(vector_backend='PGVECTOR'), session, generation),
            VectorStore,
        )
        assert isinstance(
            create_vector_store(settings, session, generation), MilvusVectorStore,
        )
