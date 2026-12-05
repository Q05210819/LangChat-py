"""``memory.embed`` and the independent memory vector namespace.

Memory vectors live in ``aigc_memory_embedding``, keyed by memory+model fingerprint. They are
never written to ``aigc_segment_vector`` and do not belong to a knowledge index generation:
memory and knowledge are retrieved through separate tables with separate filters. Retrieval
applies the same owner/org predicate as the CRUD endpoints, so a revoked share disappears on
the next query.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.billing import metering
from app.billing.entities import SOURCE_MEMORY_EMBED
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.memory.access import memory_predicate
from app.memory.entities import (
    MEMORY_ACTIVE,
    Memory,
    MemoryEmbedding,
)
from app.models.entities import Model
from app.models.service import ModelService
from app.settings import Settings

EMBED_JOB_KIND = 'memory.embed'


@dataclass(frozen=True)
class MemoryHit:
    memory_id: str
    content: str
    kind: str
    scope: str
    score: float


def _payload(job: Job) -> dict:
    try:
        value = json.loads(job.payload or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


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
        self, db: AsyncSession, memory: Memory, *, adapter=None,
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
        if adapter is None:
            async with self.client_factory() as client:
                adapter = await self.adapter_factory(db, model, client)
                with metering.metering_context(
                    organization_id=memory.organization_id,
                    source=SOURCE_MEMORY_EMBED,
                    scene='MEMORY_EMBED',
                    db=db,
                ):
                    batch = await adapter.embed([memory.content])
        else:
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

    async def search(
        self, db: AsyncSession, principal: Principal, query_vector: list[float], *,
        model_fingerprint: str | None = None, top_k: int = 5,
    ) -> list[MemoryHit]:
        """Cosine search over visible, confirmed and unexpired memory only."""
        if not query_vector:
            return []
        clauses = [
            memory_predicate(
                principal, 'read',
                org_sharing_enabled=self.settings.memory_org_sharing_enabled,
            ),
            Memory.status == MEMORY_ACTIVE,
            MemoryEmbedding.index_status == 'ready',
        ]
        now = now_ms()
        query = (
            select(Memory, MemoryEmbedding)
            .join(MemoryEmbedding, MemoryEmbedding.memory_id == Memory.id)
            .where(*clauses)
        )
        if model_fingerprint:
            query = query.where(MemoryEmbedding.model_fingerprint == model_fingerprint)
        hits: list[MemoryHit] = []
        for memory, embedding in await db.execute(query):
            if memory.expires_at is not None and memory.expires_at <= now:
                continue
            try:
                vector = json.loads(embedding.embedding or '[]')
                vector = [float(value) for value in vector]
            except (TypeError, ValueError):
                continue
            score = _cosine(query_vector, vector)
            if score <= 0.0:
                continue
            hits.append(MemoryHit(
                memory_id=memory.id,
                content=memory.content,
                kind=memory.kind,
                scope=memory.scope,
                score=score,
            ))
        hits.sort(key=lambda hit: (-hit.score, hit.memory_id))
        return hits[:max(1, top_k)]

    async def run_claimed(
        self, context: JobContext, lease: leases.JobLease,
    ) -> tuple[str, dict]:
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != lease.attempt_token
            ):
                return 'skipped', {}
            payload = _payload(job)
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
        lease = leases.JobLease(
            job_id=context.job_id,
            attempt=context.attempt,
            attempt_token=context.attempt_token,
            worker_id=context.worker_id,
        )
        status, detail = await self.service.run_claimed(context, lease)
        if status == 'skipped':
            return JobResult(status='skipped')
        return JobResult(status='handled', detail=detail)