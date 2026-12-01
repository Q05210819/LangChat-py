"""Retrieval scope, filters and revision safety.

The vector query applies knowledge visibility, enabled flags and content revisions in the
same SQL statement as the similarity search. A top-k search that first recalled globally
and filtered afterwards would fail these tests.
"""

import pytest
from sqlalchemy import update

import app.files.entities  # noqa: F401  aigc_docs.oss_id references aigc_oss
from app.api.errors import PlatformError
from app.auth.entities import Organization, User
from app.auth.principal import Principal
from app.db import Base, Database
from app.knowledge.entities import (
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.indexing import IndexingService, enqueue_index
from app.knowledge.retrieval import KnowledgeHit, RetrievalRequest, RetrievalService
from app.models.entities import Model
from app.models.types import EmbeddingBatch
from app.settings import Settings

ORG = 'org_default'
ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset(),
)
BOB = Principal(
    kind='USER', subject_id='bob', organization_id=ORG, user_id='bob',
    permissions=frozenset(),
)


def vector_for(text: str) -> tuple[float, float, float]:
    if 'alpha' in text:
        return (1.0, 0.0, 0.0)
    if 'beta' in text:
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


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "retrieval.db"}',
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        for user_id in ('alice', 'bob'):
            session.add(User(id=user_id, organization_id=ORG, username=user_id,
                             password_hash='x', status=1))
    yield db, settings
    await db.close()


async def seed_indexed(database, settings, *, visibility='PRIVATE', segments=None,
                       document_enabled=True, knowledge_id='kb-1', document_id='doc-1'):
    segments = segments or [('seg-0', 'alpha one', True), ('seg-1', 'beta two', True)]
    async with database.sessions.begin() as db:
        db.add(Model(
            id='embed-model', organization_id=ORG, name='embedding', type='EMBEDDINGS',
            provider='OPENAI', model='test-embed', config_json='{"dimension": 3}',
        ))
        db.add(KnowledgeBase(
            id=knowledge_id, organization_id=ORG, owner_id='alice', name='知识库',
            visibility=visibility, vector_model_id='embed-model', max_results=5,
            min_score=0.0, status=1,
        ))
        db.add(KnowledgeDocument(
            id=document_id, organization_id=ORG, knowledge_id=knowledge_id,
            owner_id='alice', name='notes.txt', enabled=document_enabled,
            embed_status='pending',
        ))
        for index, (segment_id, content, enabled) in enumerate(segments):
            db.add(KnowledgeSegment(
                id=segment_id, organization_id=ORG, knowledge_id=knowledge_id,
                document_id=document_id, name=f'片段 {index}', content=content,
                position=index, enabled=enabled, content_revision=1, status=0,
            ))

    service = IndexingService(
        settings, database,
        adapter_factory=fake_adapter,
    )
    async with database.sessions.begin() as db:
        ref = await enqueue_index(db, ALICE, document_id)
    result = await service.run_job(ref.job_id, 'worker')
    assert result is not None and result.status == 'succeeded'
    return {'knowledge': knowledge_id, 'document': document_id}


def retrieval_for(database, settings):
    return RetrievalService(
        settings, database,
        adapter_factory=fake_adapter,
    )


async def test_private_knowledge_denied_and_org_shared_readable(database):
    db, settings = database
    ids = await seed_indexed(db, settings, visibility='PRIVATE')
    service = retrieval_for(db, settings)

    with pytest.raises(PlatformError) as denied:
        await service.retrieve(RetrievalRequest(
            principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha',
        ))
    assert denied.value.http_status == 403

    hits = await service.retrieve(RetrievalRequest(
        principal=ALICE, knowledge_ids=[ids['knowledge']], query='alpha', top_k=1,
    ))
    assert [hit.segment_id for hit in hits] == ['seg-0']

    async with db.sessions.begin() as session:
        await session.execute(update(KnowledgeBase).where(
            KnowledgeBase.id == ids['knowledge'],
        ).values(visibility='ORG'))
    hits = await service.retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha', top_k=1,
    ))
    assert [hit.segment_id for hit in hits] == ['seg-0']

    # Sharing is revoked after the first retrieval; the next one re-checks policy.
    async with db.sessions.begin() as session:
        await session.execute(update(KnowledgeBase).where(
            KnowledgeBase.id == ids['knowledge'],
        ).values(visibility='PRIVATE'))
    with pytest.raises(PlatformError) as denied:
        await service.retrieve(RetrievalRequest(
            principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha',
        ))
    assert denied.value.code == 'AUTH_403'


async def test_enabled_filters_run_before_top_k(database):
    db, settings = database
    ids = await seed_indexed(db, settings, visibility='ORG', segments=[
        ('best-disabled', 'alpha disabled', False),
        ('second', 'alpha enabled', True),
        ('other', 'beta other', True),
    ])
    service = retrieval_for(db, settings)

    hits = await service.retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha', top_k=1,
    ))
    assert [hit.segment_id for hit in hits] == ['second']
    assert hits[0].score > 0.99

    async with db.sessions.begin() as session:
        await session.execute(update(KnowledgeDocument).where(
            KnowledgeDocument.id == ids['document'],
        ).values(enabled=False))
    assert await service.retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha', top_k=1,
    )) == []


async def test_min_score_and_content_revision(database):
    db, settings = database
    ids = await seed_indexed(db, settings, visibility='ORG', segments=[
        ('alpha', 'alpha text', True),
        ('beta', 'beta text', True),
    ])
    service = retrieval_for(db, settings)

    hits = await service.retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha',
        top_k=5, min_score=0.9,
    ))
    assert [hit.segment_id for hit in hits] == ['alpha']

    # Edit the segment: content_revision changes, the stored vector no longer matches.
    async with db.sessions.begin() as session:
        await session.execute(update(KnowledgeSegment).where(
            KnowledgeSegment.id == 'alpha',
        ).values(content='alpha rewritten', content_revision=2))
    assert await service.retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha', top_k=5,
    )) == []


async def test_hits_include_reference_fields(database):
    db, settings = database
    ids = await seed_indexed(db, settings, visibility='ORG')
    hits = await retrieval_for(db, settings).retrieve(RetrievalRequest(
        principal=BOB, knowledge_ids=[ids['knowledge']], query='alpha', top_k=1,
    ))
    hit = hits[0]
    assert isinstance(hit, KnowledgeHit)
    assert hit.knowledge_name == '知识库'
    assert hit.document_name == 'notes.txt'
    assert hit.content_revision == 1
    assert hit.content == 'alpha one'
    reference = hit.reference()
    assert reference['knowledgeId'] == ids['knowledge']
    assert reference['docsId'] == ids['document']
    assert reference['segmentId'] == 'seg-0'
    assert reference['score'] == pytest.approx(hit.score)
    assert reference['metadata']['contentRevision'] == 1
