"""Index jobs: lease fencing, worker recovery and generation activation.

These tests use a real SQLite database and the real job/indexing code. Only the model
upstream is controlled: the embedder returns deterministic three-dimensional vectors.
No claim is made about a real Redis/Celery/PostgreSQL deployment here.
"""

import asyncio

import pytest
from sqlalchemy import select, update

import app.files.entities  # noqa: F401  aigc_docs.oss_id references aigc_oss
from app.api.errors import PlatformError
from app.auth.entities import Organization, User
from app.auth.principal import Principal
from app.db import Base, Database
from app.jobs import leases
from app.jobs.entities import Job
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.indexing import IndexingService, enqueue_index
from app.models.entities import Model
from app.models.types import EmbeddingBatch
from app.settings import Settings

ORG = 'org_default'
PRINCIPAL = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset(),
)


def vector_for(text: str) -> tuple[float, float, float]:
    if 'alpha' in text:
        return (1.0, 0.0, 0.0)
    if 'beta' in text:
        return (0.0, 1.0, 0.0)
    return (0.0, 0.0, 1.0)


class FakeEmbedder:
    """Controlled embedding upstream with deterministic, inspectable vectors."""

    def __init__(self):
        self.calls: list[list[str]] = []

    async def embed(self, texts):
        self.calls.append(list(texts))
        return EmbeddingBatch(
            model_fingerprint='OPENAI:test-embed',
            dimension=3,
            vectors=tuple(vector_for(text) for text in texts),
        )


class BrokenEmbedder:
    async def embed(self, texts):
        raise PlatformError('MODEL_EMBEDDING_INVALID', '向量响应格式不合法', 502)


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "jobs.db"}',
        max_attempts=3,
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        session.add(User(id='alice', organization_id=ORG, username='alice',
                         password_hash='x', status=1))
    yield db, settings
    await db.close()


async def seed_document(database, segments=('alpha one', 'beta two')):
    async with database.sessions.begin() as db:
        model = Model(
            id='embed-model', organization_id=ORG, name='embedding', type='EMBEDDINGS',
            provider='OPENAI', model='test-embed', config_json='{"dimension": 3}',
        )
        kb = KnowledgeBase(
            id='kb-1', organization_id=ORG, owner_id='alice', name='库',
            visibility='PRIVATE', vector_model_id=model.id, status=1,
        )
        doc = KnowledgeDocument(
            id='doc-1', organization_id=ORG, knowledge_id=kb.id, owner_id='alice',
            name='notes.txt', enabled=True, embed_status='pending',
        )
        db.add_all([model, kb, doc])
        for index, text in enumerate(segments):
            db.add(KnowledgeSegment(
                id=f'seg-{index}', organization_id=ORG, knowledge_id=kb.id,
                document_id=doc.id, name=f'seg {index}', content=text,
                position=index, enabled=True, content_revision=1, status=0,
            ))
    return {'knowledge': kb.id, 'document': doc.id, 'segments': len(segments)}


def service_for(database, settings, embedder=None):
    embedder = embedder or FakeEmbedder()

    async def adapter_factory(db, model, client):
        return embedder

    return IndexingService(settings, database, adapter_factory=adapter_factory)


async def test_duplicate_delivery_and_expired_worker_are_fenced(database):
    db, settings = database
    ids = await seed_document(db)

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])
    assert ref.job_id and ref.generation_id

    async with db.sessions.begin() as session:
        first = await leases.claim_job(session, ref.job_id, 'worker-a')
        assert first is not None
        assert first.attempt == 1
        # A duplicate delivery of the same job cannot steal an active lease.
        assert await leases.claim_job(session, ref.job_id, 'worker-b') is None
        assert await leases.heartbeat(session, first) is True

    async with db.sessions.begin() as session:
        await session.execute(update(Job).where(Job.id == ref.job_id).values(
            lease_expires_at=0,
        ))
        recovered = await leases.reconcile_jobs(session, stale_after_ms=0)
        assert ref.job_id in recovered
        job = await session.get(Job, ref.job_id)
        assert job.status == 'queued'
        assert job.attempt == 1

    async with db.sessions.begin() as session:
        second = await leases.claim_job(session, ref.job_id, 'worker-b')
        assert second is not None
        assert second.attempt == 2
        assert second.attempt_token != first.attempt_token
        # The old worker wakes up after recovery; every write-back must be rejected.
        assert await leases.heartbeat(session, first) is False
        assert await leases.complete_job(session, first) is False
        assert await leases.complete_job(session, second) is True

    async with db.sessions.begin() as session:
        job = await session.get(Job, ref.job_id)
        assert job.status == 'succeeded'
        assert job.attempt_token is None


async def test_retry_limit_and_permanent_failure(database):
    db, settings = database
    ids = await seed_document(db)

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])
        job = await session.get(Job, ref.job_id)
        job.max_attempts = 1

    async with db.sessions.begin() as session:
        lease = await leases.claim_job(session, ref.job_id, 'worker-a')
        await session.execute(update(Job).where(Job.id == ref.job_id).values(
            lease_expires_at=0,
        ))
        await leases.reconcile_jobs(session, stale_after_ms=0)
        job = await session.get(Job, ref.job_id)
        assert job.status == 'failed'
        assert '租约' in (job.error or '')

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])
        lease = await leases.claim_job(session, ref.job_id, 'worker-a')
        assert await leases.fail_job(session, lease, '确定性解析错误', permanent=True)
        job = await session.get(Job, ref.job_id)
        assert job.status == 'failed'
        assert job.attempt_token is None
        assert await leases.reconcile_jobs(session, stale_after_ms=0) == []


async def test_newer_generation_supersedes_old_worker(database):
    db, settings = database
    ids = await seed_document(db)
    service = service_for(db, settings)

    async with db.sessions.begin() as session:
        first_ref = await enqueue_index(session, PRINCIPAL, ids['document'])
    async with db.sessions.begin() as session:
        first_lease = await leases.claim_job(session, first_ref.job_id, 'worker-a')
        assert first_lease is not None

    # Re-indexing creates a new generation; the old worker must not activate it.
    async with db.sessions.begin() as session:
        second_ref = await enqueue_index(session, PRINCIPAL, ids['document'])
    assert second_ref.generation_id != first_ref.generation_id

    async with db.sessions.begin() as session:
        result = await service.build(session, first_lease, FakeEmbedder())
        assert result.status == 'skipped'
        generation = await session.get(IndexGeneration, first_ref.generation_id)
        assert generation.status == 'superseded'
        document = await session.get(KnowledgeDocument, ids['document'])
        assert document.embed_status == 'pending'

    async with db.sessions.begin() as session:
        second_lease = await leases.claim_job(session, second_ref.job_id, 'worker-b')
        assert second_lease is not None
        result = await service.build(session, second_lease, FakeEmbedder())
        assert result.status == 'succeeded'
        generation = await session.get(IndexGeneration, second_ref.generation_id)
        assert generation.status == 'active'
        document = await session.get(KnowledgeDocument, ids['document'])
        assert document.embed_status == 'completed'
        assert document.indexing_status == 1
        assert document.active_generation_id == second_ref.generation_id
        segments = list(await session.scalars(select(KnowledgeSegment).where(
            KnowledgeSegment.document_id == ids['document'],
        )))
        assert all(segment.status == 1 and segment.index_hash for segment in segments)


async def test_stale_attempt_token_cannot_activate_after_recovery(database):
    db, settings = database
    ids = await seed_document(db)
    service = service_for(db, settings)

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])
    async with db.sessions.begin() as session:
        stale = await leases.claim_job(session, ref.job_id, 'worker-a')
        await session.execute(update(Job).where(Job.id == ref.job_id).values(
            lease_expires_at=0,
        ))
        await leases.reconcile_jobs(session, stale_after_ms=0)

    async with db.sessions.begin() as session:
        current = await leases.claim_job(session, ref.job_id, 'worker-b')
        assert current is not None
        # The recovered worker resumes and tries to commit with the old token.
        result = await service.build(session, stale, FakeEmbedder())
        assert result.status == 'skipped'
        generation = await session.get(IndexGeneration, ref.generation_id)
        assert generation.status == 'building'
        document = await session.get(KnowledgeDocument, ids['document'])
        assert document.embed_status == 'pending'

        result = await service.build(session, current, FakeEmbedder())
        assert result.status == 'succeeded'
        generation = await session.get(IndexGeneration, ref.generation_id)
        assert generation.status == 'active'


async def test_deterministic_embedding_failure_is_not_retried(database):
    db, settings = database
    ids = await seed_document(db)
    service = service_for(db, settings, BrokenEmbedder())

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])
    async with db.sessions.begin() as session:
        lease = await leases.claim_job(session, ref.job_id, 'worker-a')
        result = await service.build(session, lease, BrokenEmbedder())
        assert result.status == 'failed'
        job = await session.get(Job, ref.job_id)
        assert job.status == 'failed'
        assert job.attempt_token is None
        document = await session.get(KnowledgeDocument, ids['document'])
        assert document.embed_status == 'failed'
        assert document.embed_error
        assert await leases.reconcile_jobs(session, stale_after_ms=0) == []


async def test_run_job_claims_and_activates_end_to_end(database):
    db, settings = database
    ids = await seed_document(db)
    service = service_for(db, settings)

    async with db.sessions.begin() as session:
        ref = await enqueue_index(session, PRINCIPAL, ids['document'])

    result = await asyncio.wait_for(
        service.run_job(ref.job_id, 'worker-a'), timeout=10,
    )
    assert result is not None
    assert result.status == 'succeeded'

    async with db.sessions.begin() as session:
        job = await session.get(Job, ref.job_id)
        assert job.status == 'succeeded'
        assert job.progress == 100
        generation = await session.get(IndexGeneration, ref.generation_id)
        assert generation.status == 'active'
        assert generation.segment_count == ids['segments']
