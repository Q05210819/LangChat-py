"""Document indexing as a recoverable job.

Enqueue creates a new :class:`IndexGeneration` and a queued job in one transaction, and
supersedes any generation that is still building for the same document. A worker may run
twice, late, or after another worker recovered the job: activation is fenced by the
attempt token, by the generation still being current, and by every embedded segment
keeping its ``content_revision``. Vectors are written to the generation's own collection,
so a stale worker can never overwrite the active index.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import suppress
from dataclasses import dataclass
from uuid import uuid4

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.billing import entitlements, metering
from app.billing.entities import METRIC_VECTOR_BYTE, SOURCE_KNOWLEDGE, SOURCE_KNOWLEDGE_EMBED
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.vectorstore import create_vector_store
from app.models.adapters import ModelAdapter
from app.models.entities import Model
from app.models.service import ModelService, parse_config
from app.settings import Settings
from app.tenancy.context import tenant_bypass

JOB_KIND = 'knowledge.index'
RETRYABLE_CODES = frozenset({
    'MODEL_TIMEOUT', 'MODEL_RATE_LIMITED', 'MODEL_UPSTREAM_UNAVAILABLE',
    'MODEL_UPSTREAM_ERROR', 'INDEX_SEGMENTS_CHANGED',
    'KNOWLEDGE_VECTOR_TIMEOUT', 'KNOWLEDGE_VECTOR_RATE_LIMITED',
    'KNOWLEDGE_VECTOR_UNAVAILABLE', 'KNOWLEDGE_VECTOR_UPSTREAM_ERROR',
})


@dataclass(frozen=True)
class JobRef:
    job_id: str
    generation_id: str


@dataclass(frozen=True)
class IndexBuildResult:
    status: str
    error: str | None = None
    segments: int = 0


def _payload(job: Job) -> dict:
    try:
        parsed = json.loads(job.payload or '{}')
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _same_org(job: Job, *rows) -> bool:
    """Payload ids are untrusted: every row they resolve must share the job's tenant."""
    return all(row.organization_id == job.organization_id for row in rows)


def _fingerprint(model: Model) -> str:
    return f'{model.provider.strip().upper()}:{model.model}'


async def enqueue_index(
    db: AsyncSession, principal: Principal, document_id: str,
) -> JobRef:
    """Create a generation + job for one document; older building generations are fenced."""
    document = await db.get(KnowledgeDocument, document_id)
    if document is None or document.organization_id != principal.organization_id:
        raise PlatformError('COMMON_404', '文档不存在', 404)
    await authorize(db, principal, 'update', ResourceRef('knowledge', document.knowledge_id))
    knowledge = await db.get(KnowledgeBase, document.knowledge_id)
    if knowledge is None:
        raise PlatformError('COMMON_404', '知识库不存在', 404)
    if not knowledge.vector_model_id:
        raise PlatformError(
            'KNOWLEDGE_VECTOR_MODEL_MISSING', '知识库未配置向量模型，无法建立索引', 400,
        )
    model = await db.get(Model, knowledge.vector_model_id)
    if (
        model is None
        or model.organization_id != principal.organization_id
        or model.type != 'EMBEDDINGS'
    ):
        raise PlatformError(
            'KNOWLEDGE_VECTOR_MODEL_MISSING', '知识库的向量模型不存在或类型不正确', 400,
        )
    dimension = parse_config(model.config_json).get('dimension')
    if not isinstance(dimension, int) or isinstance(dimension, bool) or dimension <= 0:
        raise PlatformError(
            'KNOWLEDGE_VECTOR_MODEL_MISSING', '向量模型未声明有效维度', 400,
        )

    await db.execute(update(IndexGeneration).where(
        IndexGeneration.document_id == document.id,
        IndexGeneration.status == 'building',
    ).values(status='superseded'))

    generation_id = uuid4().hex
    generation = IndexGeneration(
        id=generation_id,
        organization_id=principal.organization_id,
        knowledge_id=document.knowledge_id,
        document_id=document.id,
        embedding_model_id=model.id,
        fingerprint=_fingerprint(model),
        dimension=dimension,
        status='building',
        collection=f'idx_{generation_id}',
        creator=principal.subject_id,
        updater=principal.subject_id,
    )
    db.add(generation)
    job = Job(
        organization_id=principal.organization_id,
        kind=JOB_KIND,
        status='queued',
        payload=json.dumps(
            {'generationId': generation_id, 'documentId': document.id},
            ensure_ascii=False,
        ),
        attempt=0,
        max_attempts=3,
        available_at=now_ms(),
        progress=0,
        creator=principal.subject_id,
        updater=principal.subject_id,
    )
    db.add(job)

    document.embed_status = 'pending'
    document.embed_error = None
    document.embed_start_time = now_ms()
    document.embed_end_time = None
    document.indexing_status = 0
    document.updater = principal.subject_id
    await db.flush()
    return JobRef(job_id=job.id, generation_id=generation_id)


def _internal_principal(document: KnowledgeDocument) -> Principal:
    return Principal(
        kind='USER',
        subject_id=document.owner_id,
        organization_id=document.organization_id,
        user_id=document.owner_id,
        permissions=frozenset(),
    )


async def enqueue_index_internal(db: AsyncSession, document_id: str) -> JobRef:
    """Queue indexing on behalf of the document owner.

    Job handlers have no user session, so the owner is the acting principal and the same
    ``update`` authorization applies. Callers must never write ``active_generation_id``
    directly; a parser/reparse job may only hand off to this function.
    """
    document = await db.get(KnowledgeDocument, document_id)
    if document is None:
        raise PlatformError('COMMON_404', '文档不存在', 404)
    return await enqueue_index(db, _internal_principal(document), document.id)


class IndexingService:
    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
    ):
        self.settings = settings
        self.database = database
        self.models = ModelService(settings)
        self.adapter_factory = adapter_factory or self.models.adapter
        self.client_factory = client_factory or httpx.AsyncClient

    # -- job driver ------------------------------------------------------------------

    async def run_job(self, job_id: str, worker_id: str) -> IndexBuildResult | None:
        """Claim one job and build it; ``None`` means another worker owns it."""
        lease_ms = self.settings.job_lease_seconds * 1000
        async with self.database.sessions.begin() as db:
            lease = await leases.claim_job(db, job_id, worker_id, lease_ms=lease_ms)
        if lease is None:
            return None
        return await self.run_claimed(job_id, lease)

    async def run_claimed(
        self, job_id: str, lease: leases.JobLease,
    ) -> IndexBuildResult | None:
        """Build an already-claimed job. The dispatcher owns the claim in its flow."""
        keep_alive = asyncio.create_task(self._keep_alive(lease))
        try:
            async with self.database.sessions.begin() as db:
                job = await db.get(Job, job_id)
                generation = None
                model = None
                if job is not None:
                    generation = await db.get(
                        IndexGeneration, _payload(job).get('generationId', ''),
                    )
                if generation is not None and not _same_org(job, generation):
                    generation = None
                if generation is not None:
                    model = await db.get(Model, generation.embedding_model_id)
                    if model is not None and not _same_org(job, model):
                        model = None
                if model is None:
                    error = '索引版本或向量模型已不存在'
                    await leases.fail_job(db, lease, error, permanent=True)
                    return IndexBuildResult('failed', error)
                async with self.client_factory() as client:
                    embedder = await self.adapter_factory(db, model, client)
                    return await self.build(db, lease, embedder)
        finally:
            keep_alive.cancel()
            with suppress(asyncio.CancelledError):
                await keep_alive

    async def _keep_alive(self, lease: leases.JobLease) -> None:
        interval = self.settings.job_heartbeat_seconds
        lease_ms = self.settings.job_lease_seconds * 1000
        while True:
            await asyncio.sleep(interval)
            async with self.database.sessions.begin() as db:
                if not await leases.heartbeat(db, lease, lease_ms=lease_ms):
                    return

    async def run_due(self, worker_id: str, limit: int = 1) -> list[IndexBuildResult]:
        # Worker-level scan across tenants; each build checks its rows against the
        # job's organization (``_same_org``).
        with tenant_bypass('index worker: scan due index jobs of all tenants'):
            async with self.database.sessions.begin() as db:
                job_ids = list(await db.scalars(select(Job.id).where(
                    Job.kind == JOB_KIND,
                    Job.status == 'queued',
                    Job.available_at <= now_ms(),
                ).order_by(Job.available_at, Job.create_time).limit(limit)))
        results: list[IndexBuildResult] = []
        for job_id in job_ids:
            result = await self.run_job(job_id, worker_id)
            if result is not None:
                results.append(result)
        return results

    # -- build -----------------------------------------------------------------------

    async def build(
        self, db: AsyncSession, lease: leases.JobLease, embedder: ModelAdapter,
    ) -> IndexBuildResult:
        job = await db.get(Job, lease.job_id)
        if (
            job is None
            or job.status != 'running'
            or job.attempt_token != lease.attempt_token
        ):
            return IndexBuildResult('skipped')

        payload = _payload(job)
        generation = await db.get(IndexGeneration, payload.get('generationId', ''))
        document = await db.get(KnowledgeDocument, payload.get('documentId', ''))
        if (
            generation is None or document is None
            or not _same_org(job, generation, document)
            or generation.document_id != document.id
        ):
            error = '索引任务缺少目标文档或版本'
            await leases.fail_job(db, lease, error, permanent=True)
            return IndexBuildResult('failed', error)
        if generation.status != 'building':
            # A newer enqueue superseded this generation; the work is obsolete.
            await leases.complete_job(db, lease)
            return IndexBuildResult('skipped')

        try:
            return await self._build_generation(db, lease, generation, document, embedder)
        except PlatformError as exc:
            permanent = exc.code not in RETRYABLE_CODES
            await leases.fail_job(db, lease, exc.message, permanent=permanent)
            if permanent:
                generation.status = 'failed'
                document.embed_status = 'failed'
                document.embed_error = exc.message
                document.embed_end_time = now_ms()
                document.indexing_status = 0
            await db.flush()
            return IndexBuildResult('failed', exc.message)

    async def _build_generation(
        self, db: AsyncSession, lease: leases.JobLease,
        generation: IndexGeneration, document: KnowledgeDocument,
        embedder: ModelAdapter,
    ) -> IndexBuildResult:
        segments = list(await db.scalars(
            select(KnowledgeSegment).where(
                KnowledgeSegment.organization_id == document.organization_id,
                KnowledgeSegment.document_id == document.id,
                KnowledgeSegment.enabled.is_(True),
            ).order_by(KnowledgeSegment.position, KnowledgeSegment.id)
        ))
        expected = {segment.id: segment.content_revision for segment in segments}

        store = create_vector_store(self.settings, db, generation)
        await store.clear()
        batch_size = self.settings.index_embed_batch_size
        for start in range(0, len(segments), batch_size):
            batch = segments[start:start + batch_size]
            with metering.metering_context(
                organization_id=document.organization_id,
                source=SOURCE_KNOWLEDGE_EMBED,
                scene='KNOWLEDGE_INDEX',
                db=db,
            ):
                embedded = await embedder.embed([segment.content for segment in batch])
            if (
                embedded.model_fingerprint != generation.fingerprint
                or embedded.dimension != generation.dimension
            ):
                raise PlatformError(
                    'MODEL_DIMENSION_MISMATCH',
                    '向量模型与索引版本不一致，拒绝写入混合向量',
                    502,
                )
            if len(embedded.vectors) != len(batch):
                raise PlatformError(
                    'MODEL_EMBEDDING_INVALID', '向量数量与分段数量不一致', 502,
                )
            # Vector storage is billed by the float32 payload actually written
            # (dimension × 4 bytes × vectors); a HARD limit refuses the batch first.
            vector_bytes = int(embedded.dimension) * 4 * len(embedded.vectors)
            await entitlements.status_gate(db, document.organization_id)
            await entitlements.check_available(
                db, document.organization_id, METRIC_VECTOR_BYTE, vector_bytes,
            )
            await store.add_many(list(zip(batch, embedded.vectors)))
            await metering.record(
                metric=METRIC_VECTOR_BYTE,
                quantity=vector_bytes,
                organization_id=document.organization_id,
                source=SOURCE_KNOWLEDGE,
                resource_type='index_generation',
                resource_id=generation.id,
                idempotency_key=f'index:{generation.id}:vectors:{start}',
                db=db,
                enforce=False,
            )
        await db.flush()

        current_segments = list(await db.scalars(
            select(KnowledgeSegment)
            .where(
                KnowledgeSegment.organization_id == document.organization_id,
                KnowledgeSegment.document_id == document.id,
                KnowledgeSegment.enabled.is_(True),
            )
            .execution_options(populate_existing=True)
        ))
        current = {segment.id: segment.content_revision for segment in current_segments}
        if current != expected:
            raise PlatformError(
                'INDEX_SEGMENTS_CHANGED', '分段在索引过程中发生变化，稍后重试', 409,
            )

        # Fence activation: completing the job is the conditional write that proves this
        # attempt still owns the lease; if it loses, nothing is activated.
        if not await leases.complete_job(db, lease):
            return IndexBuildResult('skipped')

        await db.execute(update(IndexGeneration).where(
            IndexGeneration.organization_id == document.organization_id,
            IndexGeneration.document_id == document.id,
            IndexGeneration.status == 'active',
            IndexGeneration.id != generation.id,
        ).values(status='retired'))
        generation.status = 'active'
        generation.activated_at = now_ms()
        generation.segment_count = len(current_segments)

        document.active_generation_id = generation.id
        document.embed_status = 'completed'
        document.embed_error = None
        document.embed_end_time = now_ms()
        document.indexing_status = 1
        document.segment_count = len(current_segments)
        document.char_count = sum(len(segment.content) for segment in current_segments)

        for segment in current_segments:
            segment.status = 1
            segment.index_hash = hashlib.sha256(
                f'{generation.fingerprint}:{segment.content_revision}:'
                f'{segment.content}'.encode(),
            ).hexdigest()
        await db.flush()
        return IndexBuildResult('succeeded', segments=len(current_segments))


class IndexJobHandler:
    """Adapter from the kind registry to :class:`IndexingService`.

    The dispatcher has already claimed the lease, so the handler rebuilds the same
    :class:`JobLease` from the context and delegates to ``run_claimed``. Indexing owns its
    own complete/fail transitions; the dispatcher's post-processing is a no-op.
    """

    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
    ):
        self.service = IndexingService(
            settings, database,
            adapter_factory=adapter_factory, client_factory=client_factory,
        )

    async def __call__(self, context: JobContext, database) -> JobResult:
        lease = leases.JobLease(
            job_id=context.job_id,
            attempt=context.attempt,
            attempt_token=context.attempt_token,
            worker_id=context.worker_id,
        )
        result = await self.service.run_claimed(context.job_id, lease)
        if result is None:
            return JobResult(status='skipped')
        if result.status == 'failed':
            return JobResult(status='handled')
        return JobResult(status='succeeded')
