"""``memory.cleanup``: purge tombstoned/expired memory after deletion.

Delete writes a tombstone first, so retrieval stops immediately; the vectors and cached
content are removed later by this job. A cleanup failure rolls the whole transaction back,
leaving the tombstone in place for the next attempt — it never reports a purge that did not
happen.

Purged rows keep only operation metadata (reason, timestamps); the content is blanked, the
source message link is cleared, and every vector for the memory is deleted. The audit trail
therefore records that a memory existed and was removed without retaining the erased text.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from sqlalchemy import delete, select

from app.auth.entities import now_ms
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.memory.entities import (
    MEMORY_ACTIVE,
    MEMORY_PURGED,
    MEMORY_TOMBSTONED,
    ConversationSummary,
    Memory,
    MemoryEmbedding,
    MemorySetting,
)
from app.runtime.entities import Conversation
from app.settings import Settings

CLEANUP_JOB_KIND = 'memory.cleanup'
DAY_MS = 24 * 60 * 60 * 1000


@dataclass
class CleanupOutcome:
    status: str
    purged: int = 0
    vectors: int = 0
    summaries: int = 0
    error: str | None = None
    skipped_ids: list[str] = field(default_factory=list)


def _payload(job: Job) -> dict:
    try:
        value = json.loads(job.payload or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _operation_metadata(raw: str | None, *, purged_at: int) -> str:
    try:
        value = json.loads(raw or '{}')
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    # Never carry erased content forward; only explainability metadata survives.
    value.pop('content', None)
    value['purgedAt'] = purged_at
    return json.dumps(value, ensure_ascii=False)


async def enqueue_cleanup(
    db, *, organization_id: str, owner_id: str, memory_ids: list[str] | None = None,
    actor: str | None = None,
) -> str:
    payload: dict = {'ownerId': owner_id}
    if memory_ids:
        payload['memoryIds'] = list(memory_ids)
    job = Job(
        organization_id=organization_id,
        kind=CLEANUP_JOB_KIND,
        status='queued',
        payload=json.dumps(payload, ensure_ascii=False),
        attempt=0,
        max_attempts=3,
        available_at=now_ms(),
        progress=0,
        creator=actor or owner_id,
        updater=actor or owner_id,
    )
    db.add(job)
    await db.flush()
    return job.id


class MemoryCleanupService:
    def __init__(self, settings: Settings, database):
        self.settings = settings
        self.database = database

    async def run_claimed(
        self, context: JobContext, lease: leases.JobLease,
    ) -> CleanupOutcome:
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != lease.attempt_token
            ):
                return CleanupOutcome('skipped')
            payload = _payload(job)
            owner_id = str(payload.get('ownerId') or job.creator or '')
            if not owner_id:
                await leases.fail_job(db, lease, '缺少 ownerId', permanent=True)
                return CleanupOutcome('failed', error='缺少 ownerId')

            now = now_ms()
            query = select(Memory).where(
                Memory.organization_id == context.organization_id,
                Memory.owner_id == owner_id,
                Memory.status.in_((MEMORY_TOMBSTONED, MEMORY_ACTIVE)),
            )
            memory_ids = payload.get('memoryIds')
            if isinstance(memory_ids, list) and memory_ids:
                query = query.where(Memory.id.in_([str(value) for value in memory_ids]))
            query = query.limit(self.settings.memory_cleanup_batch_size)
            rows = list(await db.scalars(query))

            purged = 0
            vectors = 0
            for memory in rows:
                if memory.status == MEMORY_ACTIVE:
                    if memory.expires_at is None or memory.expires_at > now:
                        continue
                    # Expired confirmed memory is tombstoned in the same pass, then purged.
                    memory.status = MEMORY_TOMBSTONED
                result = await db.execute(delete(MemoryEmbedding).where(
                    MemoryEmbedding.memory_id == memory.id,
                ))
                vectors += result.rowcount or 0
                memory.content = ''
                memory.source_message_id = None
                memory.metadata_json = _operation_metadata(
                    memory.metadata_json, purged_at=now,
                )
                memory.status = MEMORY_PURGED
                memory.updater = owner_id
                purged += 1

            summaries = await self._expire_summaries(
                db, context.organization_id, owner_id, now,
            )
            await db.flush()
            await leases.complete_job(db, lease)
            return CleanupOutcome(
                'succeeded', purged=purged, vectors=vectors, summaries=summaries,
            )

    async def _expire_summaries(
        self, db, organization_id: str, owner_id: str, now: int,
    ) -> int:
        """Delete summary references older than the owner's retention window.

        Summaries are derived data; the original messages are never touched. Deleting the
        stale summary only drops a redundant context fragment.
        """
        setting = await db.scalar(select(MemorySetting).where(
            MemorySetting.user_id == owner_id,
            MemorySetting.organization_id == organization_id,
        ))
        days = (
            setting.retention_days
            if setting is not None and setting.retention_days
            else self.settings.memory_default_retention_days
        )
        cutoff = now - days * DAY_MS
        conversation_ids = list(await db.scalars(select(Conversation.id).where(
            Conversation.organization_id == organization_id,
            Conversation.owner_id == owner_id,
        )))
        if not conversation_ids:
            return 0
        result = await db.execute(delete(ConversationSummary).where(
            ConversationSummary.organization_id == organization_id,
            ConversationSummary.conversation_id.in_(conversation_ids),
            ConversationSummary.update_time < cutoff,
        ))
        return result.rowcount or 0


class MemoryCleanupJobHandler:
    def __init__(self, settings: Settings, database):
        self.service = MemoryCleanupService(settings, database)

    async def __call__(self, context: JobContext, database) -> JobResult:
        lease = leases.JobLease(
            job_id=context.job_id,
            attempt=context.attempt,
            attempt_token=context.attempt_token,
            worker_id=context.worker_id,
        )
        outcome = await self.service.run_claimed(context, lease)
        if outcome.status == 'skipped':
            return JobResult(status='skipped')
        return JobResult(
            status='handled',
            detail={
                'purged': outcome.purged,
                'vectors': outcome.vectors,
                'summaries': outcome.summaries,
                'error': outcome.error,
            },
        )