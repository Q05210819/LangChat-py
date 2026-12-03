"""``memory.extract``: deterministic, explainable candidate extraction.

Extraction is opt-in twice over: a ``aigc_memory_setting`` row must exist and both
``enabled`` and ``extraction_enabled`` must be true. Without a row nothing is written — the
privacy default. Candidates are only ever written as ``PENDING_CONFIRMATION`` and therefore
never enter retrieval before the user confirms them.

The extractor is deliberately rule-based rather than calling a model: it is deterministic,
auditable and needs no external service, so the acceptance tests never claim a model call
that did not happen. Each candidate records the source message and the marker that matched.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.memory.access import primary_department
from app.memory.entities import (
    MEMORY_ORG,
    MEMORY_PENDING,
    MEMORY_PRIVATE,
    Memory,
    MemorySetting,
)
from app.runtime.entities import Conversation, Message
from app.settings import Settings

EXTRACT_JOB_KIND = 'memory.extract'
MAX_CONTENT_CHARS = 500

_REMEMBER_MARKERS = ('记住', '记一下', 'remember')
_PREFERENCE_MARKERS = (
    '我偏好', '我喜欢', '我更喜欢', '我不喜欢', '我习惯', '我通常',
    'i prefer', 'i like',
)


@dataclass(frozen=True)
class Candidate:
    content: str
    kind: str
    confidence: float
    source_message_id: str
    message_seq: int
    reason: str


@dataclass(frozen=True)
class ExtractionOutcome:
    status: str
    candidates: int = 0
    opted_out: bool = False
    error: str | None = None


def _match(text: str) -> tuple[str, float, str] | None:
    lowered = text.lower()
    if any(marker in lowered for marker in _REMEMBER_MARKERS):
        return 'FACT', 0.9, 'explicit_remember'
    if any(marker in lowered for marker in _PREFERENCE_MARKERS):
        return 'PREFERENCE', 0.65, 'preference_marker'
    return None


def extract_candidates(
    messages, *, max_candidates: int = 20,
) -> list[Candidate]:
    """Return explainable candidates from user-authored messages only."""
    candidates: list[Candidate] = []
    seen: set[str] = set()
    for message in messages:
        if getattr(message, 'role', '') != 'user':
            continue
        text = (getattr(message, 'message', '') or '').strip()
        if not text:
            continue
        matched = _match(text)
        if matched is None:
            continue
        kind, confidence, reason = matched
        if len(text) > MAX_CONTENT_CHARS:
            text = text[:MAX_CONTENT_CHARS] + '…'
        source_id = str(getattr(message, 'id', '') or '')
        if not source_id or source_id in seen:
            continue
        seen.add(source_id)
        candidates.append(Candidate(
            content=text,
            kind=kind,
            confidence=confidence,
            source_message_id=source_id,
            message_seq=int(getattr(message, 'seq', 0) or 0),
            reason=reason,
        ))
        if len(candidates) >= max_candidates:
            break
    return candidates


def _payload(job: Job) -> dict:
    try:
        value = json.loads(job.payload or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def enqueue_extraction(
    db: AsyncSession, *, organization_id: str, conversation_id: str, owner_id: str,
    message_ids: list[str] | None = None, actor: str | None = None,
) -> str:
    """Queue one extraction job. The caller commits before scheduling."""
    payload: dict = {
        'conversationId': conversation_id,
        'ownerId': owner_id,
    }
    if message_ids:
        payload['messageIds'] = list(message_ids)
    job = Job(
        organization_id=organization_id,
        kind=EXTRACT_JOB_KIND,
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


class MemoryExtractionService:
    def __init__(self, settings: Settings, database):
        self.settings = settings
        self.database = database

    async def run_claimed(
        self, context: JobContext, lease: leases.JobLease,
    ) -> ExtractionOutcome:
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != lease.attempt_token
            ):
                return ExtractionOutcome('skipped')
            payload = _payload(job)
            conversation_id = str(payload.get('conversationId') or '')
            owner_id = str(payload.get('ownerId') or job.creator or '')
            conversation = await db.get(Conversation, conversation_id)
            if (
                conversation is None
                or conversation.organization_id != context.organization_id
                or conversation.owner_id != owner_id
            ):
                await leases.fail_job(db, lease, '会话不存在', permanent=True)
                return ExtractionOutcome('failed', error='会话不存在')

            setting = await db.scalar(select(MemorySetting).where(
                MemorySetting.user_id == owner_id,
                MemorySetting.organization_id == context.organization_id,
            ))
            if setting is None or not setting.enabled or not setting.extraction_enabled:
                # No opt-in means no candidates — not an error, just nothing to do.
                await leases.complete_job(db, lease)
                return ExtractionOutcome('succeeded', opted_out=True)

            query = select(Message).where(
                Message.conversation_id == conversation_id,
                Message.organization_id == context.organization_id,
            )
            message_ids = payload.get('messageIds')
            if isinstance(message_ids, list) and message_ids:
                query = query.where(Message.id.in_([str(value) for value in message_ids]))
            messages = list(await db.scalars(query.order_by(Message.seq, Message.id)))
            candidates = extract_candidates(
                messages, max_candidates=self.settings.memory_extract_max_candidates,
            )

            existing = set(await db.scalars(select(Memory.source_message_id).where(
                Memory.organization_id == context.organization_id,
                Memory.owner_id == owner_id,
                Memory.source_message_id.in_(
                    [candidate.source_message_id for candidate in candidates]
                ),
            ))) if candidates else set()

            department = await primary_department(db, owner_id)
            scope = setting.scope if setting.scope in ('PRIVATE', 'ORG') else MEMORY_PRIVATE
            if scope == MEMORY_ORG and not department:
                # ORG memory must carry a department; without one it stays private.
                scope = MEMORY_PRIVATE

            created = 0
            for candidate in candidates:
                if candidate.source_message_id in existing:
                    continue
                db.add(Memory(
                    organization_id=context.organization_id,
                    owner_id=owner_id,
                    department_id=department if scope == MEMORY_ORG else None,
                    scope=scope,
                    kind=candidate.kind,
                    content=candidate.content,
                    source_message_id=candidate.source_message_id,
                    confidence=candidate.confidence,
                    status=MEMORY_PENDING,
                    metadata_json=json.dumps({
                        'source': 'message',
                        'messageSeq': candidate.message_seq,
                        'reason': candidate.reason,
                    }, ensure_ascii=False),
                    creator=owner_id,
                    updater=owner_id,
                ))
                created += 1
            await db.flush()
            await leases.complete_job(db, lease)
            return ExtractionOutcome('succeeded', candidates=created)


class MemoryExtractJobHandler:
    """Kind-registry adapter. The dispatcher already claimed the lease."""

    def __init__(self, settings: Settings, database):
        self.service = MemoryExtractionService(settings, database)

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
                'candidates': outcome.candidates,
                'optedOut': outcome.opted_out,
                'error': outcome.error,
            },
        )