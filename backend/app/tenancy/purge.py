"""Tenant deletion purge job (SaaS Wave 5-B).

Deleting a tenant is split into a fixed, resumable sequence of steps recorded in
``aigc_tenant_deletion_step``. Each invocation of the ``tenancy.lifecycle.purge`` job
executes as many not-yet-completed steps as fit inside
``tenant_purge_step_budget_seconds`` and then schedules a fresh job at the current time
for the remainder. A step that fails is retried with exponential backoff up to
``tenant_purge_max_attempts``; after that the deletion is marked ``FAILED`` and the
organization row is deliberately left in place so an operator can fix the underlying
service and retry.

The one-step ledger drives idempotency: a step is claimed with a conditional status move
to ``RUNNING`` and is only marked ``DONE`` when the work commits. Re-running a step is
therefore always safe, and a crashed invocation leaves no step half-recorded.

The audit ledger (``aigc_tenant_lifecycle_event``) and the deletion ledger
(``aigc_tenant_deletion`` / ``_step``) deliberately have no foreign key to
``organizations`` so they survive the organization row's physical deletion. The purge job
itself uses ``tenant_bypass`` because it must reach every tenant table, including rows
whose tenant filter is not the acting request's organization.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Awaitable, Callable

from sqlalchemy import bindparam, delete, inspect, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import Organization, now_ms
from app.auth.entities import Session as AuthSession
from app.db import Base, Database
from app.files.entities import StoredFile
from app.files.factory import create_storage
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.knowledge import milvus, pgvector
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
    SegmentSearch,
    SegmentVector,
)
from app.memory.entities import ConversationSummary, Memory, MemoryEmbedding
from app.runtime.entities import (
    Conversation,
    Message,
    Run,
    RunCheckpointRef,
    RunEventRow,
)
from app.settings import Settings
from app.tenancy.audit import record_lifecycle_event
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import (
    DELETION_CANCELED,
    DELETION_COMPLETED,
    DELETION_FAILED,
    DELETION_MODES,
    DELETION_REQUESTED,
    DELETION_RUNNING,
    DELETION_SCHEDULED,
    STEP_DONE,
    STEP_FAILED,
    STEP_PENDING,
    STEP_RUNNING,
    CheckpointThread,
    TenantDeletion,
    TenantDeletionStep,
)
from app.workspace.entities import WorkspaceFile

logger = logging.getLogger(__name__)

PURGE_JOB_KIND = 'tenancy.lifecycle.purge'

# Fixed order. ``delete_organization`` is the point of no return; ``audit_finalize`` runs
# immediately afterwards in the same transaction regardless of the time budget, because
# there is no organization row left to address a follow-up job to.
STEP_ORDER: tuple[str, ...] = (
    'revoke_and_cancel',
    'object_storage',
    'vector_collections',
    'knowledge_tables',
    'memory_and_runtime',
    'checkpoints',
    'delete_organization',
    'audit_finalize',
)

# Ledger/audit tables must outlive the organization row. ``organizations`` is handled
# explicitly after every tenant table has been emptied.
KEEP_TABLES = frozenset({
    'organizations',
    'aigc_tenant_lifecycle_event',
    'aigc_tenant_deletion',
    'aigc_tenant_deletion_step',
})

_SAVER_TABLES = ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints')
_THREAD_CHUNK = 500


def _error_text(exc: Exception) -> str:
    if isinstance(exc, PlatformError):
        return exc.code
    if isinstance(exc, ValueError):
        return str(exc)[:400]
    return f'{type(exc).__name__}: {exc}'[:400]


@dataclass
class PurgeContext:
    settings: Settings
    organization_id: str
    deletion: TenantDeletion


StepFunction = Callable[[AsyncSession, PurgeContext], Awaitable[dict]]


# --------------------------------------------------------------------------- steps


async def _step_revoke_and_cancel(db: AsyncSession, ctx: PurgeContext) -> dict:
    now = now_ms()
    sessions = await db.execute(update(AuthSession).where(
        AuthSession.organization_id == ctx.organization_id,
        AuthSession.revoked_at.is_(None),
    ).values(revoked_at=now))
    jobs = await db.execute(update(Job).where(
        Job.organization_id == ctx.organization_id,
        Job.status == 'queued',
    ).values(status='failed', error='ORGANIZATION_INACTIVE'))
    return {
        'sessionsRevoked': sessions.rowcount or 0,
        'jobsCanceled': jobs.rowcount or 0,
    }


async def _step_object_storage(db: AsyncSession, ctx: PurgeContext) -> dict:
    organization_id = ctx.organization_id
    # ``aigc_workspace_file.oss_id`` has no ON DELETE action; the referencing metadata
    # rows must go before the object rows can be removed. Step 5 deletes this table again
    # idempotently.
    workspace_files = await db.execute(
        delete(WorkspaceFile).where(WorkspaceFile.organization_id == organization_id),
    )
    rows = (await db.execute(select(
        StoredFile.object_key, StoredFile.platform,
    ).where(StoredFile.organization_id == organization_id))).all()
    deleted = 0
    storage = None
    for object_key, platform in rows:
        if storage is None:
            storage = create_storage(ctx.settings)
        if (platform or 'LOCAL') != storage.platform:
            # Bytes live in a backend this process is not configured for. Fail closed so
            # deletion is retried/fails rather than silently orphaning tenant data.
            raise PlatformError(
                'FILE_STORAGE_NOT_CONFIGURED',
                '对象存储后端与记录不一致，无法删除租户对象',
                503,
            )
        storage.delete(object_key)
        deleted += 1
    objects = await db.execute(
        delete(StoredFile).where(StoredFile.organization_id == organization_id),
    )
    return {
        'workspaceFiles': workspace_files.rowcount or 0,
        'objectsDeleted': deleted,
        'ossRows': objects.rowcount or 0,
    }


async def _step_vector_collections(db: AsyncSession, ctx: PurgeContext) -> dict:
    collections = (await db.execute(select(IndexGeneration.collection).where(
        IndexGeneration.organization_id == ctx.organization_id,
    ))).scalars().all()
    backend = (ctx.settings.vector_backend or 'PGVECTOR').upper()
    dropped = 0
    for collection in collections:
        if not collection:
            continue
        if backend == 'MILVUS':
            await milvus.drop_collection(ctx.settings, collection)
        else:
            await pgvector.drop_collection(db, collection)
        dropped += 1
    return {'collectionsDropped': dropped}


async def _step_knowledge_tables(db: AsyncSession, ctx: PurgeContext) -> dict:
    organization_id = ctx.organization_id
    counts: dict[str, int] = {}
    # Children before parents: vectors/search rows first, the knowledge root last.
    for model in (
        SegmentVector, SegmentSearch, KnowledgeSegment, IndexGeneration,
        KnowledgeDocument, KnowledgeBase,
    ):
        result = await db.execute(delete(model).where(model.organization_id == organization_id))
        counts[model.__tablename__] = result.rowcount or 0
    return counts


async def _backfill_checkpoint_threads(db: AsyncSession, organization_id: str) -> int:
    """Copy run thread ids into the surviving mapping table before runs are removed.

    Step 5 deletes conversations, which cascades to runs; step 6 needs the set of
    thread ids to remove the LangGraph saver rows, so any run created before the mapping
    backfill existed is mirrored here first.
    """
    existing = set((await db.execute(select(CheckpointThread.thread_id).where(
        CheckpointThread.organization_id == organization_id,
    ))).scalars().all())
    runs = (await db.execute(select(Run.id, Run.checkpoint_thread_id).where(
        Run.organization_id == organization_id,
        Run.checkpoint_thread_id.is_not(None),
    ))).all()
    now = now_ms()
    added = 0
    for run_id, thread_id in runs:
        if not thread_id or thread_id in existing:
            continue
        db.add(CheckpointThread(
            organization_id=organization_id,
            thread_id=thread_id,
            run_id=run_id,
            scope='WORKFLOW',
            created_at=now,
        ))
        existing.add(thread_id)
        added += 1
    if added:
        await db.flush()
    return added


async def _step_memory_and_runtime(db: AsyncSession, ctx: PurgeContext) -> dict:
    organization_id = ctx.organization_id
    mapped = await _backfill_checkpoint_threads(db, organization_id)
    counts: dict[str, int] = {'checkpointThreadsBackfilled': mapped}
    for model in (
        MemoryEmbedding, Memory, ConversationSummary, Message, Conversation,
        WorkspaceFile,
    ):
        result = await db.execute(delete(model).where(model.organization_id == organization_id))
        counts[model.__tablename__] = result.rowcount or 0
    return counts


async def _saver_table_exists(db: AsyncSession, name: str) -> bool:
    bind = db.get_bind()
    if bind.dialect.name == 'postgresql':
        found = await db.scalar(
            text('SELECT to_regclass(:name) IS NOT NULL'), {'name': name},
        )
        return bool(found)
    # The saver tables are not in ORM metadata, so their presence is discovered on the
    # live connection. Postgres uses ``to_regclass``; other dialects (SQLite in tests)
    # use the portable inspector.
    return bool(await db.run_sync(
        lambda sync_session: inspect(sync_session.connection()).has_table(name),
    ))


async def _delete_by_thread(
    db: AsyncSession, table: str, thread_ids: list[str],
) -> int:
    deleted = 0
    statement = text(f'DELETE FROM {table} WHERE thread_id IN :ids').bindparams(
        bindparam('ids', expanding=True),
    )
    for start in range(0, len(thread_ids), _THREAD_CHUNK):
        chunk = thread_ids[start:start + _THREAD_CHUNK]
        result = await db.execute(statement, {'ids': chunk})
        deleted += result.rowcount or 0
    return deleted


async def delete_saver_rows(
    db: AsyncSession, thread_ids: Iterable[str],
) -> dict[str, int]:
    """Delete LangGraph saver rows for ``thread_ids`` inside the caller's transaction.

    Shared by the tenant purge (step 6) and account erasure. The saver tables are not
    part of ORM metadata, so they can only be addressed by thread id, and the caller must
    delete them *before* removing the run rows that carry that mapping. Only the three
    thread-keyed tables are touched: ``checkpoint_migrations`` is global schema state and
    has no ``thread_id`` column.
    """
    unique = sorted({thread for thread in thread_ids if thread})
    counts: dict[str, int] = {}
    if not unique:
        return counts
    for table in _SAVER_TABLES:
        if await _saver_table_exists(db, table):
            counts[table] = await _delete_by_thread(db, table, unique)
    return counts


async def _step_checkpoints(db: AsyncSession, ctx: PurgeContext) -> dict:
    organization_id = ctx.organization_id
    thread_ids = (await db.execute(select(CheckpointThread.thread_id).where(
        CheckpointThread.organization_id == organization_id,
    ))).scalars().all()
    run_threads = (await db.execute(select(Run.checkpoint_thread_id).where(
        Run.organization_id == organization_id,
        Run.checkpoint_thread_id.is_not(None),
    ))).scalars().all()
    unique = sorted({thread for thread in [*thread_ids, *run_threads] if thread})

    counts: dict[str, int] = await delete_saver_rows(db, unique)

    for model in (RunEventRow, RunCheckpointRef, Run):
        result = await db.execute(delete(model).where(model.organization_id == organization_id))
        counts[model.__tablename__] = result.rowcount or 0
    return counts


async def _step_delete_organization(db: AsyncSession, ctx: PurgeContext) -> dict:
    organization_id = ctx.organization_id
    is_sqlite = db.get_bind().dialect.name == 'sqlite'
    if is_sqlite:
        # Defer self-referential NO-ACTION checks (menus.parent_id,
        # departments.parent_id) until the whole row set is gone at commit time.
        await db.execute(text('PRAGMA defer_foreign_keys=ON'))

    deleted = 0
    tables = 0
    # ``sorted_tables`` is parent-first; reversed removes dependents before the rows
    # they reference. Every tenant table carries ``organization_id``.
    for table in reversed(Base.metadata.sorted_tables):
        if table.name in KEEP_TABLES:
            continue
        if 'organization_id' not in table.c:
            continue
        result = await db.execute(
            table.delete().where(table.c.organization_id == organization_id),
        )
        deleted += result.rowcount or 0
        tables += 1
    organization = Base.metadata.tables['organizations']
    result = await db.execute(
        organization.delete().where(organization.c.id == organization_id),
    )
    return {'tablesCleared': tables, 'rowsDeleted': deleted, 'organizations': result.rowcount or 0}


async def _step_audit_finalize(db: AsyncSession, ctx: PurgeContext) -> dict:
    erasure = ctx.deletion.mode == 'ERASURE'
    deletion = await db.get(TenantDeletion, ctx.deletion.id)
    await record_lifecycle_event(
        db, ctx.organization_id, 'ORGANIZATION_ERASED',
        detail={'erasure': erasure},
    )
    if deletion is not None:
        deletion.status = DELETION_COMPLETED
        deletion.completed_at = now_ms()
        deletion.last_error = None
        await db.flush()
    return {'erasure': erasure}


STEP_FUNCTIONS: dict[str, StepFunction] = {
    'revoke_and_cancel': _step_revoke_and_cancel,
    'object_storage': _step_object_storage,
    'vector_collections': _step_vector_collections,
    'knowledge_tables': _step_knowledge_tables,
    'memory_and_runtime': _step_memory_and_runtime,
    'checkpoints': _step_checkpoints,
    'delete_organization': _step_delete_organization,
    'audit_finalize': _step_audit_finalize,
}


# ------------------------------------------------------------------- scheduling API


def _payload(deletion_id: str, organization_id: str) -> str:
    # No PII: ids only.
    return json.dumps(
        {'deletionId': deletion_id, 'organizationId': organization_id},
        ensure_ascii=False, sort_keys=True, separators=(',', ':'),
    )


async def enqueue_purge_job(
    db: AsyncSession,
    settings: Settings,
    organization_id: str,
    deletion_id: str,
    available_at: int,
) -> Job:
    job = Job(
        organization_id=organization_id,
        kind=PURGE_JOB_KIND,
        status='queued',
        payload=_payload(deletion_id, organization_id),
        attempt=0,
        max_attempts=settings.job_max_attempts,
        available_at=available_at,
        progress=0,
    )
    db.add(job)
    await db.flush()
    return job


async def fail_queued_purge_jobs(db: AsyncSession, organization_id: str, error: str) -> int:
    result = await db.execute(update(Job).where(
        Job.organization_id == organization_id,
        Job.kind == PURGE_JOB_KIND,
        Job.status == 'queued',
    ).values(status='failed', error=error))
    return result.rowcount or 0


async def create_deletion(
    db: AsyncSession,
    settings: Settings,
    organization: Organization,
    *,
    mode: str,
    actor_account_id: str | None,
    idempotency_key: str,
    reason: str | None = None,
) -> tuple[TenantDeletion, bool]:
    """Create (or resume) one deletion; return ``(deletion, created)``.

    A repeated ``idempotencyKey`` never creates a second deletion or a second job. A
    ``FAILED`` deletion may be resumed: its failed steps are re-opened and one new purge
    job is queued, which is the documented operator retry path.
    """
    if mode not in DELETION_MODES:
        raise PlatformError('COMMON_400', '不支持的删除模式', 400)

    existing = await db.scalar(select(TenantDeletion).where(
        TenantDeletion.idempotency_key == idempotency_key,
    ))
    now = now_ms()
    if existing is not None:
        if existing.status in (DELETION_FAILED, DELETION_REQUESTED):
            await db.execute(update(TenantDeletionStep).where(
                TenantDeletionStep.deletion_id == existing.id,
                TenantDeletionStep.status.in_((STEP_PENDING, STEP_FAILED, STEP_RUNNING)),
            ).values(
                status=STEP_PENDING, attempt=0, last_error=None,
                started_at=None, completed_at=None, detail_json='{}',
            ))
            existing.status = DELETION_SCHEDULED
            existing.last_error = None
            scheduled_for = now if existing.mode != 'SOFT_DELETE' else existing.scheduled_for
            await enqueue_purge_job(
                db, settings, existing.organization_id, existing.id, scheduled_for,
            )
            await db.flush()
        return existing, False

    grace_ms = settings.tenant_deletion_grace_days * 86_400_000
    scheduled_for = now + grace_ms if mode == 'SOFT_DELETE' else now
    deletion = TenantDeletion(
        organization_id=organization.id,
        idempotency_key=idempotency_key,
        status=DELETION_SCHEDULED,
        mode=mode,
        requested_by_account_id=actor_account_id,
        requested_at=now,
        scheduled_for=scheduled_for,
        last_error=None,
        attempts=0,
    )
    db.add(deletion)
    await db.flush()
    for step_key in STEP_ORDER:
        db.add(TenantDeletionStep(
            deletion_id=deletion.id,
            organization_id=organization.id,
            step_key=step_key,
            status=STEP_PENDING,
            attempt=0,
        ))
    await db.flush()
    await enqueue_purge_job(db, settings, organization.id, deletion.id, scheduled_for)
    return deletion, True


async def cancel_deletion(
    db: AsyncSession, settings: Settings, organization_id: str,
) -> TenantDeletion | None:
    """Cancel a not-yet-running deletion. Returns the deletion or ``None`` if none."""
    deletion = await db.scalar(
        select(TenantDeletion)
        .where(
            TenantDeletion.organization_id == organization_id,
            TenantDeletion.status.in_((DELETION_REQUESTED, DELETION_SCHEDULED)),
        )
        .order_by(TenantDeletion.requested_at.desc())
    )
    if deletion is None:
        return None
    running = await db.scalar(select(TenantDeletionStep.id).where(
        TenantDeletionStep.deletion_id == deletion.id,
        TenantDeletionStep.status == STEP_RUNNING,
    ))
    if running is not None:
        return None
    deletion.status = DELETION_CANCELED
    await fail_queued_purge_jobs(db, organization_id, 'DELETION_CANCELED')
    await db.flush()
    return deletion


# ------------------------------------------------------------------------ the job


class PurgeJobHandler:
    """Execute bounded slices of a tenant purge, one invocation per job lease."""

    def __init__(self, settings: Settings, database: Database):
        self.settings = settings
        self.database = database

    async def __call__(self, context: JobContext, database: Database) -> JobResult:
        payload = context.payload or {}
        deletion_id = payload.get('deletionId')
        organization_id = payload.get('organizationId')
        if not isinstance(deletion_id, str) or not deletion_id \
                or not isinstance(organization_id, str) or not organization_id:
            # A malformed payload can never become valid on retry.
            return JobResult(status='handled')
        try:
            await self._run(deletion_id, organization_id)
        except Exception:
            # Let the lease/reconciler decide; the step ledger records the real failure.
            raise
        return JobResult(status='succeeded')

    async def _run(self, deletion_id: str, organization_id: str) -> None:
        deadline = time.monotonic() + max(1, self.settings.tenant_purge_step_budget_seconds)
        with tenant_bypass('tenant purge job (destructive, platform scope)'):
            async with self.database.sessions.begin() as db:
                deletion = await db.get(TenantDeletion, deletion_id)
                if deletion is None or deletion.status in (
                    DELETION_COMPLETED, DELETION_CANCELED,
                ):
                    return
                if deletion.status == DELETION_FAILED:
                    # Terminal until an operator explicitly retries via /delete.
                    return
                deletion.status = DELETION_RUNNING
                deletion.started_at = deletion.started_at or now_ms()
                ctx = PurgeContext(
                    settings=self.settings,
                    organization_id=organization_id,
                    deletion=deletion,
                )
                steps = (await db.execute(select(TenantDeletionStep).where(
                    TenantDeletionStep.deletion_id == deletion_id,
                ))).scalars().all()
                by_key = {step.step_key: step for step in steps}
                continuation: int | None = None

                for key in STEP_ORDER:
                    step = by_key.get(key)
                    if step is None:
                        step = TenantDeletionStep(
                            deletion_id=deletion_id,
                            organization_id=organization_id,
                            step_key=key,
                            status=STEP_PENDING,
                            attempt=0,
                        )
                        db.add(step)
                        await db.flush()
                        by_key[key] = step
                    if step.status == STEP_DONE:
                        continue
                    # Never defer audit_finalize: by the time it is reached the
                    # organization row may already be gone.
                    if key != 'audit_finalize' and time.monotonic() >= deadline:
                        continuation = now_ms()
                        break
                    outcome = await self._execute_step(db, ctx, step, key)
                    if outcome == 'terminal':
                        continuation = None
                        break
                    if outcome == 'retry':
                        attempt = max(1, int(step.attempt or 1))
                        backoff = self.settings.tenant_purge_retry_seconds * 1000
                        continuation = now_ms() + backoff * (2 ** (attempt - 1))
                        break

                if continuation is not None:
                    await enqueue_purge_job(
                        db, self.settings, organization_id, deletion_id, continuation,
                    )
                await db.flush()

    async def _execute_step(
        self,
        db: AsyncSession,
        ctx: PurgeContext,
        step: TenantDeletionStep,
        key: str,
    ) -> str:
        step.status = STEP_RUNNING
        step.attempt = int(step.attempt or 0) + 1
        step.started_at = now_ms()
        step.completed_at = None
        step.last_error = None
        await db.flush()
        try:
            # A savepoint rolls back only this step's partial writes while keeping the
            # claim/attempt accounting and the failure record.
            async with db.begin_nested():
                detail = await STEP_FUNCTIONS[key](db, ctx)
        except Exception as exc:  # noqa: BLE001 - classified and recorded below
            step.status = STEP_FAILED
            step.last_error = _error_text(exc)
            await record_lifecycle_event(
                db, ctx.organization_id, 'ORGANIZATION_PURGE_STEP',
                detail={
                    'stepKey': key,
                    'status': STEP_FAILED,
                    'error': step.last_error,
                },
            )
            if int(step.attempt) >= self.settings.tenant_purge_max_attempts:
                deletion = await db.get(TenantDeletion, ctx.deletion.id)
                if deletion is not None:
                    deletion.status = DELETION_FAILED
                    deletion.last_error = step.last_error
                    deletion.completed_at = now_ms()
                await record_lifecycle_event(
                    db, ctx.organization_id, 'ORGANIZATION_PURGE_FAILED',
                    detail={'stepKey': key, 'error': step.last_error},
                )
                await db.flush()
                return 'terminal'
            await db.flush()
            return 'retry'

        step.status = STEP_DONE
        step.completed_at = now_ms()
        step.detail_json = json.dumps(detail or {}, ensure_ascii=False, sort_keys=True)
        await record_lifecycle_event(
            db, ctx.organization_id, 'ORGANIZATION_PURGE_STEP',
            detail={'stepKey': key, 'status': STEP_DONE, 'rows': detail},
        )
        await db.flush()
        return 'done'


__all__ = [
    'KEEP_TABLES',
    'PURGE_JOB_KIND',
    'STEP_ORDER',
    'PurgeJobHandler',
    'cancel_deletion',
    'create_deletion',
    'delete_saver_rows',
    'enqueue_purge_job',
    'fail_queued_purge_jobs',
]