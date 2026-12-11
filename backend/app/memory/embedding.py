"""``memory.embed`` and the independent memory vector namespace.

Memory vectors live in ``aigc_memory_embedding``, keyed by memory+model fingerprint. They are
never written to ``aigc_segment_vector`` and do not belong to a knowledge index generation:
memory and knowledge are retrieved through separate tables with separate filters. Retrieval
applies the same owner/org predicate as the CRUD endpoints, so a revoked share disappears on
the next query.
"""

from __future__ import annotations

import json

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.billing import metering
from app.billing.entities import SOURCE_MEMORY_EMBED
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.memory.entities import (
    MEMORY_ACTIVE,
    Memory,
    MemoryEmbedding,
)
from app.models.entities import Model
from app.models.service import ModelService
from app.settings import Settings

EMBED_JOB_KIND = 'memory.embed'


async def enqueue_embed(
    db: AsyncSession, *, organization_id: str, memory_id: str, actor: str | None,
) -> str:
    job = Job(
        organization_id=organization_id,
        kind=EMBED_JOB_KIND,
        status='queued',
        payload=json.dumps({'memoryId': memory_id}, ensure_ascii=False),
        attempt=0,
        max_attempts=3,
        available_at=now_ms(),
        progress=0,
        creator=actor,
        updater=actor,
    )
    db.add(job)
    await db.flush()
    return job.id


class MemoryEmbeddingService:
    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
    ):
        self.settings = settings
        self.database = database
        self.models = ModelService(settings)
        self.adapter_factory = adapter_factory or self.models.adapter
        self.client_factory = client_factory or httpx.AsyncClient

    async def embed_memory(
        self, db: AsyncSession, memory: Memory,
    ) -> MemoryEmbedding:
        """Embed one memory through the configured memory model and upsert its vector."""
        model_id = self.settings.memory_embedding_model_id
        if not model_id:
            raise PlatformError(
                'MEMORY_EMBED_UNAVAILABLE', '未配置记忆向量模型', 503,
            )
        model = await db.get(Model, model_id)
        if (
            model is None
            or model.organization_id != memory.organization_id
            or model.type != 'EMBEDDINGS'
        ):
            raise PlatformError(
                'MEMORY_EMBED_UNAVAILABLE', '记忆向量模型不存在', 503,
            )
        async with self.client_factory() as client:
            adapter = await self.adapter_factory(db, model, client)
            with metering.metering_context(
                organization_id=memory.organization_id,
                source=SOURCE_MEMORY_EMBED,
                scene='MEMORY_EMBED',
                db=db,
            ):
                batch = await adapter.embed([memory.content])
        if not batch.vectors:
            raise PlatformError('MEMORY_EMBED_FAILED', '记忆向量生成失败', 502)
        vector = list(batch.vectors[0])
        fingerprint = batch.model_fingerprint
        row = await db.scalar(select(MemoryEmbedding).where(
            MemoryEmbedding.memory_id == memory.id,
            MemoryEmbedding.model_fingerprint == fingerprint,
        ))
        if row is None:
            row = MemoryEmbedding(
                memory_id=memory.id,
                organization_id=memory.organization_id,
                namespace='memory',
                model_fingerprint=fingerprint,
                dimension=batch.dimension,
                embedding=json.dumps(vector),
                index_status='ready',
                creator=memory.owner_id,
                updater=memory.owner_id,
            )
            db.add(row)
        else:
            row.dimension = batch.dimension
            row.embedding = json.dumps(vector)
            row.index_status = 'ready'
        await db.flush()
        return row

    async def run_claimed(
        self, context: JobContext, lease: leases.JobLease,
    ) -> tuple[str, dict]:
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if not leases.still_owned(job, lease):
                return 'skipped', {}
            payload = leases.parse_payload(job.payload)
            memory = await db.get(Memory, str(payload.get('memoryId') or ''))
            if memory is None or memory.organization_id != context.organization_id:
                await leases.fail_job(db, lease, '记忆不存在', permanent=True)
                return 'failed', {'error': '记忆不存在'}
            if memory.status != MEMORY_ACTIVE:
                # A candidate that was not confirmed (or one deleted before embedding) has
                # nothing to embed; completing honestly is not a fake success.
                await leases.complete_job(db, lease)
                return 'handled', {'embedded': False, 'reason': 'not_active'}
            if not self.settings.memory_embedding_model_id:
                await leases.complete_job(db, lease)
                return 'handled', {'embedded': False, 'reason': 'model_not_configured'}
            await self.embed_memory(db, memory)
            await leases.complete_job(db, lease)
            return 'handled', {'embedded': True}


class MemoryEmbedJobHandler:
    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
    ):
        self.service = MemoryEmbeddingService(
            settings, database, adapter_factory=adapter_factory,
            client_factory=client_factory,
        )

    async def __call__(self, context: JobContext, database) -> JobResult:
        lease = leases.JobLease.from_context(context)
        status, detail = await self.service.run_claimed(context, lease)
        if status == 'skipped':
            return JobResult(status='skipped')
        return JobResult(status='handled', detail=detail)