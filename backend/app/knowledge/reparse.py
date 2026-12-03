"""``knowledge.reparse``: rebuild a document's segments after a parser/model change.

Reconciliation finds documents whose applied parse no longer matches the desired
parser+embedding fingerprint and queues one reparse job per document. The handler parses
with the stored profile (OCR only when there is no text layer), replaces the segments and
keyword mirror, and then hands off to ``enqueue_index_internal`` — the only path that may
build and activate vectors. It never writes ``active_generation_id`` itself.

A parse failure marks the document ``FAILED`` with the reason and keeps the previous
segments: there is no empty-text success and no silent engine fallback. Credential,
configuration, unsupported-format and empty-text failures are permanent; timeouts,
unavailable services and rate limits are retried within the job's attempt budget.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.files.entities import StoredFile
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.knowledge.entities import KnowledgeBase, KnowledgeDocument, KnowledgeSegment
from app.knowledge.hybrid import delete_document_search, sync_document_search
from app.knowledge.indexing import enqueue_index_internal
from app.knowledge.ingest import (
    REPARSE_JOB_KIND,
    chunk_options,
    desired_fingerprint,
    enqueue_dirty_reparses,
    parse_with_profile,
    read_profile,
    write_ingest_settings,
)
from app.knowledge.parsers import ParseOptions
from app.knowledge.segments import SegmentSnapshot, chunk_document
from app.settings import Settings

logger = logging.getLogger(__name__)

# Transport/limit failures are worth another attempt; everything else is a configuration
# or content problem that a retry cannot fix.
RETRYABLE_PARSE_CODES = frozenset({
    'DOCLING_TIMEOUT', 'DOCLING_UNAVAILABLE', 'DOCLING_RATE_LIMITED',
    'DOC_MINERU_TIMEOUT', 'DOC_MINERU_UNAVAILABLE', 'DOC_MINERU_RATE_LIMITED',
    'DOC_LOCAL_DOCLING_TIMEOUT', 'DOC_LOCAL_DOCLING_UNAVAILABLE',
    'DOC_LOCAL_DOCLING_RATE_LIMITED',
    'DOC_OCR_TIMEOUT', 'DOC_OCR_UNAVAILABLE', 'DOC_OCR_RATE_LIMITED',
    'DOC_CONVERSION_FAILED',
})


@dataclass(frozen=True)
class ReparseOutcome:
    status: str
    error: str | None = None
    segments: int = 0
    index_job_id: str | None = None


def _payload(job: Job) -> dict:
    try:
        value = json.loads(job.payload or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _segment(
    document: KnowledgeDocument, chunk: SegmentSnapshot, position: int, actor: str,
) -> KnowledgeSegment:
    first_line = chunk.text.strip().splitlines()[0] if chunk.text.strip() else ''
    return KnowledgeSegment(
        organization_id=document.organization_id,
        knowledge_id=document.knowledge_id,
        document_id=document.id,
        name=first_line[:200] or None,
        content=chunk.text,
        position=position,
        enabled=True,
        content_revision=chunk.content_revision,
        index_hash=None,
        status=0,
        source=json.dumps(chunk.source, ensure_ascii=False),
        creator=actor,
        updater=actor,
    )


async def _stored_source(
    db: AsyncSession, document: KnowledgeDocument,
) -> tuple[str | None, str, str | None]:
    """Return ``(object_key, filename, inline_content)`` for the document's source."""
    if document.oss_id:
        stored = await db.get(StoredFile, document.oss_id)
        if stored is None or stored.revoked_at is not None:
            raise PlatformError('DOC_PARSE_FAILED', '文档文件不存在')
        return stored.object_key, stored.original_filename or document.name, None
    if document.content and document.content.strip():
        return None, document.name, document.content
    raise PlatformError('DOC_PARSE_FAILED', '文档没有可解析的内容')


class ReparseService:
    def __init__(
        self, settings: Settings, database, storage, client_factory=None,
    ):
        self.settings = settings
        self.database = database
        self.storage = storage
        self.client_factory = client_factory

    async def run_claimed(
        self, context: JobContext, lease: leases.JobLease,
    ) -> ReparseOutcome:
        index_job_ids: list[str] = []
        outcome = ReparseOutcome('skipped')
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != lease.attempt_token
            ):
                return ReparseOutcome('skipped')
            payload = _payload(job)
            document = await db.get(KnowledgeDocument, str(payload.get('documentId') or ''))
            if document is None or document.organization_id != context.organization_id:
                await leases.fail_job(db, lease, '文档不存在', permanent=True)
                return ReparseOutcome('failed', '文档不存在')
            knowledge = await db.get(KnowledgeBase, document.knowledge_id)
            if knowledge is None:
                await leases.fail_job(db, lease, '知识库不存在', permanent=True)
                return ReparseOutcome('failed', '知识库不存在')

            try:
                profile = read_profile(document.ingestion_config, self.settings)
                object_key, filename, content = await _stored_source(db, document)
                chunk_size, overlap, strategy = chunk_options(document.ingestion_config)
                parsed = await parse_with_profile(
                    self.settings, self.storage,
                    object_key=object_key, filename=filename, content=content,
                    profile=profile,
                    options=ParseOptions(chunk_size=chunk_size, overlap=overlap),
                    client_factory=self.client_factory,
                )
                chunks = chunk_document(
                    parsed.parsed, strategy=strategy,
                    chunk_size=chunk_size, overlap=overlap,
                )
                if not chunks:
                    raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
            except PlatformError as exc:
                permanent = exc.code not in RETRYABLE_PARSE_CODES
                document.embed_status = 'failed'
                document.embed_error = exc.message
                document.embed_end_time = now_ms()
                document.indexing_status = 0
                await db.flush()
                await leases.fail_job(db, lease, exc.message, permanent=permanent)
                return ReparseOutcome('failed', exc.message)

            desired = await desired_fingerprint(db, self.settings, document, knowledge)
            actor = document.updater or document.creator or document.owner_id
            await db.execute(delete(KnowledgeSegment).where(
                KnowledgeSegment.document_id == document.id,
            ))
            for position, chunk in enumerate(chunks):
                db.add(_segment(document, chunk, position, actor))
            document.ingestion_config = write_ingest_settings(
                document.ingestion_config, profile,
                chunk_size=chunk_size, overlap=overlap, strategy=strategy,
            )
            document.parser_fingerprint = desired
            document.last_parsed_fingerprint = desired
            document.embed_status = 'pending'
            document.embed_error = None
            document.embed_start_time = now_ms()
            document.embed_end_time = None
            document.indexing_status = 0
            document.segment_count = len(chunks)
            document.char_count = sum(len(chunk.text) for chunk in chunks)
            document.updater = actor
            await db.flush()
            await sync_document_search(db, document.id)

            if knowledge.vector_model_id:
                try:
                    ref = await enqueue_index_internal(db, document.id)
                except PlatformError as exc:
                    document.embed_status = 'failed'
                    document.embed_error = exc.message
                    document.embed_end_time = now_ms()
                    document.indexing_status = 0
                    await db.flush()
                    await leases.complete_job(db, lease)
                    return ReparseOutcome(
                        'failed', exc.message, segments=len(chunks),
                    )
                index_job_ids.append(ref.job_id)
                outcome = ReparseOutcome(
                    'succeeded', segments=len(chunks), index_job_id=ref.job_id,
                )
            else:
                outcome = ReparseOutcome('succeeded', segments=len(chunks))

            if not await leases.complete_job(db, lease):
                return ReparseOutcome('skipped')
        # Delivery only after commit: the index job row is the durable fact.
        return outcome


class ReparseJobHandler:
    """Kind-registry adapter for :class:`ReparseService`.

    The dispatcher already claimed the lease; the handler rebuilds it from the context.
    It records the terminal job state itself (``handled``), and delivers the follow-up
    index job only after the transaction commits.
    """

    def __init__(
        self, settings: Settings, database, storage, client_factory=None, schedule=None,
    ):
        self.settings = settings
        self.database = database
        self.service = ReparseService(
            settings, database, storage, client_factory=client_factory,
        )
        self.schedule = schedule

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
        if outcome.index_job_id and self.schedule is not None:
            await self.schedule([outcome.index_job_id])
        return JobResult(
            status='handled',
            detail={
                'segments': outcome.segments,
                'indexJobId': outcome.index_job_id,
                'error': outcome.error,
            },
        )


async def enqueue_dirty(db: AsyncSession, settings: Settings, limit: int = 100) -> list[str]:
    """Compatibility wrapper used by the reconciler."""
    return await enqueue_dirty_reparses(db, settings, limit=limit)


async def queued_reparse_document_ids(db: AsyncSession) -> set[str]:
    rows = list(await db.scalars(select(Job).where(
        Job.kind == REPARSE_JOB_KIND,
        Job.status.in_(('queued', 'running')),
    )))
    ids: set[str] = set()
    for job in rows:
        document_id = _payload(job).get('documentId')
        if document_id:
            ids.add(str(document_id))
    return ids


__all__ = [
    'REPARSE_JOB_KIND', 'ReparseJobHandler', 'ReparseService',
    'enqueue_dirty', 'queued_reparse_document_ids',
]
