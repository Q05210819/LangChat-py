"""Periodic data-retention / deletion matrix (A2).

The retention matrix in ``docs/08-phase2-plan.md`` §5 is enforced here as *physical* hard
deletes:

===================================  ============  =======================================
data                                 default        rule
===================================  ============  =======================================
long-term memory                     180 days       ``expires_at`` reached, or no expiry and
                                                    older than the window. ``ORG`` shared rows
                                                    are skipped (documented exception).
terminal run checkpoints (+ saver)    7 days       terminal run, checkpoint ref older than
                                                    the window; child saver rows first.
terminal run events                  90 days       terminal run, event older than window.
model calls / security events        365 days      row older than window.
workspace / media / OSS objects      90 days       workspace files, media tasks, unreferenced
                                                    objects and then empty workspaces.
backup                               30 days       external infrastructure — see below.
===================================  ============  =======================================

Design constraints:

* One Celery beat task, platform scope (``tenant_bypass``), bounded batches
  (``retention_batch_size``) with ``FOR UPDATE SKIP LOCKED`` so several replicas can run.
* Every batch is its own short transaction; children are deleted before parents so foreign
  keys never briefly dangle and no long table lock is taken.
* ``retention_dry_run`` counts candidates only and deletes nothing.
* Object bytes are removed through the existing ``create_storage`` abstraction. If the
  configured backend is not usable this run, OSS rows/bytes are skipped and logged; a new
  provider is never invented here.
* Backups are explicitly out of scope: there is no backup-artifact table in this repo and
  ``tenant_backup`` is a streaming export. Physical erasure of old backups is an external
  infrastructure rotation concern (docs §5: "cannot promise instant deletion of old
  backups").
"""

from __future__ import annotations

import logging

from sqlalchemy import bindparam, delete, exists, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.db import Database
from app.files.entities import StoredFile
from app.files.factory import create_storage
from app.governance.entities import SecurityEvent
from app.knowledge.entities import KnowledgeDocument
from app.media.entities import MediaTask
from app.memory.entities import (
    MEMORY_ORG,
    MEMORY_PURGED,
    Memory,
    MemoryEmbedding,
)
from app.observability.entities import ModelCall
from app.runtime.entities import Run, RunCheckpointRef, RunEventRow
from app.sandbox.entities import SandboxExecution
from app.settings import Settings
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import CheckpointThread
from app.workspace.entities import Workspace, WorkspaceFile

logger = logging.getLogger(__name__)

DAY_MS = 86_400_000

TERMINAL_RUN_STATUSES = ('COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED', 'TIMEOUT')

# LangGraph checkpoint tables owned by the saver. Created by the saver's own setup, not by
# Alembic, so they may not exist in a fresh/dev database.
_SAVER_TABLES = ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints')
_THREAD_CHUNK = 500

BACKUP_SKIP_REASON = (
    'no backup artifact table exists in this repo; tenant_backup is a streaming export, '
    'and backup rotation/physical erasure is an external infrastructure concern '
    '(docs/08-phase2-plan.md §5)'
)


class RetentionCleanupService:
    """Delete expired rows/objects in bounded, idempotent batches."""

    def __init__(self, settings: Settings, database: Database):
        self.settings = settings
        self.database = database

    # ------------------------------------------------------------------ entry point

    async def run(self, *, now: int | None = None) -> dict:
        if not self.settings.retention_enabled:
            return {
                'status': 'disabled',
                'enabled': False,
                'dryRun': bool(self.settings.retention_dry_run),
                'counts': {},
                'skipped': {},
            }

        moment = now_ms() if now is None else now
        cutoffs = {
            'memory': moment - self.settings.retention_memory_days * DAY_MS,
            'checkpoint': moment - self.settings.retention_checkpoint_days * DAY_MS,
            'runEvent': moment - self.settings.retention_run_event_days * DAY_MS,
            'modelCall': moment - self.settings.retention_model_call_days * DAY_MS,
            'securityEvent': moment - self.settings.retention_security_event_days * DAY_MS,
            'workspaceMedia': moment
            - self.settings.retention_workspace_media_days * DAY_MS,
        }
        report: dict = {
            'status': 'succeeded',
            'enabled': True,
            'dryRun': bool(self.settings.retention_dry_run),
            'cutoffs': cutoffs,
            'counts': {
                'memory': 0,
                'memoryEmbeddings': 0,
                'checkpointRefs': 0,
                'checkpointThreads': 0,
                'checkpointSaverRows': {table: 0 for table in _SAVER_TABLES},
                'runEvents': 0,
                'modelCalls': 0,
                'securityEvents': 0,
                'workspaceFiles': 0,
                'mediaTasks': 0,
                'ossObjects': 0,
                'workspaces': 0,
            },
            'skipped': {
                'orgSharedMemory': 0,
                'backup': BACKUP_SKIP_REASON,
                'objectStorage': None,
                'objectStoragePlatformMismatch': 0,
            },
        }

        with tenant_bypass('retention cleanup (periodic, platform scope)'):
            await self._cleanup_memory(cutoffs['memory'], moment, report)
            await self._cleanup_checkpoints(cutoffs['checkpoint'], report)
            await self._cleanup_run_events(cutoffs['runEvent'], report)
            await self._cleanup_model_calls(cutoffs['modelCall'], report)
            await self._cleanup_security_events(cutoffs['securityEvent'], report)
            await self._cleanup_workspace_files(cutoffs['workspaceMedia'], report)
            await self._cleanup_media_tasks(cutoffs['workspaceMedia'], report)
            await self._cleanup_oss(cutoffs['workspaceMedia'], report)
            await self._cleanup_workspaces(cutoffs['workspaceMedia'], report)

        logger.info('retention cleanup finished: %s', report)
        return report

    # ------------------------------------------------------------------- primitives

    @property
    def _batch(self) -> int:
        return int(self.settings.retention_batch_size)

    @property
    def _dry_run(self) -> bool:
        return bool(self.settings.retention_dry_run)

    async def _count(self, statement) -> int:
        async with self.database.sessions() as db:
            return int(await db.scalar(statement) or 0)

    async def _delete_batches(self, model, *conditions) -> int:
        """Delete rows matching ``conditions`` one bounded batch per transaction."""
        total = 0
        primary_key = model.__table__.primary_key.columns.values()[0]
        while True:
            async with self.database.sessions.begin() as db:
                ids = list((await db.scalars(
                    select(primary_key)
                    .where(*conditions)
                    .order_by(primary_key)
                    .limit(self._batch)
                    .with_for_update(skip_locked=True)
                )).all())
                if not ids:
                    return total
                result = await db.execute(delete(model).where(primary_key.in_(ids)))
                total += result.rowcount or 0
            if len(ids) < self._batch:
                return total

    # ----------------------------------------------------------------------- memory

    @staticmethod
    def _memory_expired_conditions(cutoff: int, moment: int):
        return or_(
            Memory.expires_at.is_not(None) & (Memory.expires_at <= moment),
            Memory.expires_at.is_(None) & (Memory.create_time <= cutoff),
            (Memory.status == MEMORY_PURGED) & (Memory.create_time <= cutoff),
        )

    async def _cleanup_memory(self, cutoff: int, moment: int, report: dict) -> None:
        expired = self._memory_expired_conditions(cutoff, moment)
        org_shared_condition = [Memory.scope == MEMORY_ORG, expired]
        report['skipped']['orgSharedMemory'] = await self._count(
            select(func.count()).select_from(Memory).where(*org_shared_condition)
        )
        if report['skipped']['orgSharedMemory']:
            logger.info(
                'retention skipped %s ORG-shared memory rows (documented exception)',
                report['skipped']['orgSharedMemory'],
            )

        conditions = [Memory.scope != MEMORY_ORG, expired]
        if self._dry_run:
            report['counts']['memory'] = await self._count(
                select(func.count()).select_from(Memory).where(*conditions)
            )
            report['counts']['memoryEmbeddings'] = await self._count(
                select(func.count())
                .select_from(MemoryEmbedding)
                .where(MemoryEmbedding.memory_id.in_(
                    select(Memory.id).where(*conditions)
                ))
            )
            return

        total = embeddings = 0
        while True:
            async with self.database.sessions.begin() as db:
                ids = list((await db.scalars(
                    select(Memory.id)
                    .where(*conditions)
                    .order_by(Memory.id)
                    .limit(self._batch)
                    .with_for_update(skip_locked=True)
                )).all())
                if not ids:
                    break
                embedding_result = await db.execute(
                    delete(MemoryEmbedding).where(MemoryEmbedding.memory_id.in_(ids))
                )
                result = await db.execute(delete(Memory).where(Memory.id.in_(ids)))
                embeddings += embedding_result.rowcount or 0
                total += result.rowcount or 0
            if len(ids) < self._batch:
                break
        report['counts']['memory'] = total
        report['counts']['memoryEmbeddings'] = embeddings

    # ------------------------------------------------------------------- checkpoints

    @staticmethod
    def _checkpoint_conditions(cutoff: int):
        other_run = aliased(Run)
        blocked_by_active_run = exists(
            select(other_run.id)
            .where(
                other_run.organization_id == Run.organization_id,
                other_run.checkpoint_thread_id == Run.checkpoint_thread_id,
                other_run.checkpoint_thread_id.is_not(None),
                other_run.status.notin_(TERMINAL_RUN_STATUSES),
            )
            .correlate(Run)
        )
        return [
            Run.status.in_(TERMINAL_RUN_STATUSES),
            RunCheckpointRef.updated_at <= cutoff,
            ~blocked_by_active_run,
        ]

    async def _cleanup_checkpoints(self, cutoff: int, report: dict) -> None:
        conditions = self._checkpoint_conditions(cutoff)
        if self._dry_run:
            report['counts']['checkpointRefs'] = await self._count(
                select(func.count())
                .select_from(RunCheckpointRef)
                .join(Run, Run.id == RunCheckpointRef.run_id)
                .where(*conditions)
            )
            report['counts']['checkpointThreads'] = await self._count_checkpoint_threads(
                conditions, cutoff,
            )
            return

        total = 0
        mappings = 0
        saver_rows = {table: 0 for table in _SAVER_TABLES}
        while True:
            async with self.database.sessions.begin() as db:
                rows = (await db.execute(
                    select(
                        RunCheckpointRef.run_id,
                        Run.organization_id,
                        Run.checkpoint_thread_id,
                    )
                    .join(Run, Run.id == RunCheckpointRef.run_id)
                    .where(*conditions)
                    .order_by(RunCheckpointRef.run_id)
                    .limit(self._batch)
                    .with_for_update(of=RunCheckpointRef, skip_locked=True)
                )).all()
                if not rows:
                    break
                run_ids = [row[0] for row in rows]
                thread_orgs: dict[str, set[str]] = {}
                for _, organization_id, thread_id in rows:
                    if thread_id:
                        thread_orgs.setdefault(thread_id, set()).add(organization_id)
                protected = await self._threads_with_unexpired_ref(
                    db, thread_orgs, cutoff,
                )
                # Saver tables are keyed by thread only. Delete a thread's bytes only when
                # every organization using that thread is made solely of expired refs too;
                # otherwise a newer terminal run sharing the thread would lose its resume
                # state even though its own retention window has not elapsed.
                threads = sorted(
                    thread for thread, orgs in thread_orgs.items()
                    if not any((org, thread) in protected for org in orgs)
                )
                if threads:
                    for table in _SAVER_TABLES:
                        if await self._saver_table_exists(db, table):
                            saver_rows[table] += await self._delete_by_thread(
                                db, table, threads,
                            )
                result = await db.execute(
                    delete(RunCheckpointRef).where(RunCheckpointRef.run_id.in_(run_ids))
                )
                total += result.rowcount or 0
                if threads:
                    mapping_result = await db.execute(
                        delete(CheckpointThread)
                        .where(CheckpointThread.thread_id.in_(threads))
                    )
                    mappings += mapping_result.rowcount or 0
            if len(rows) < self._batch:
                break
        report['counts']['checkpointRefs'] = total
        report['counts']['checkpointThreads'] = mappings
        report['counts']['checkpointSaverRows'] = saver_rows

    async def _count_checkpoint_threads(self, conditions, cutoff: int) -> int:
        """Mappings for threads whose only checkpoint references are all expired."""
        expired_run_ids = (
            select(Run.id)
            .join(RunCheckpointRef, RunCheckpointRef.run_id == Run.id)
            .where(*conditions)
        )
        protecting_ref = exists(
            select(Run.id)
            .outerjoin(RunCheckpointRef, RunCheckpointRef.run_id == Run.id)
            .where(
                Run.organization_id == CheckpointThread.organization_id,
                Run.checkpoint_thread_id == CheckpointThread.thread_id,
                or_(
                    Run.status.notin_(TERMINAL_RUN_STATUSES),
                    RunCheckpointRef.run_id.is_(None),
                    RunCheckpointRef.updated_at > cutoff,
                ),
            )
            .correlate(CheckpointThread)
        )
        statement = (
            select(func.count(func.distinct(CheckpointThread.id)))
            .where(
                exists(
                    select(Run.id)
                    .where(
                        Run.organization_id == CheckpointThread.organization_id,
                        Run.checkpoint_thread_id == CheckpointThread.thread_id,
                        Run.id.in_(expired_run_ids),
                    )
                    .correlate(CheckpointThread)
                ),
                ~protecting_ref,
            )
        )
        return await self._count(statement)

    async def _threads_with_unexpired_ref(
        self, db: AsyncSession, thread_orgs: dict[str, set[str]], cutoff: int,
    ) -> set[tuple[str, str]]:
        """Org/thread pairs that still have a live or unexpired checkpoint reference."""
        if not thread_orgs:
            return set()
        rows = (await db.execute(
            select(Run.organization_id, Run.checkpoint_thread_id)
            .outerjoin(RunCheckpointRef, RunCheckpointRef.run_id == Run.id)
            .where(
                Run.checkpoint_thread_id.in_(list(thread_orgs)),
                or_(
                    Run.status.notin_(TERMINAL_RUN_STATUSES),
                    RunCheckpointRef.run_id.is_(None),
                    RunCheckpointRef.updated_at > cutoff,
                ),
            )
            .distinct()
        )).all()
        return {(organization_id, thread_id) for organization_id, thread_id in rows}

    async def _saver_table_exists(self, db: AsyncSession, name: str) -> bool:
        if db.get_bind().dialect.name != 'postgresql':
            return False
        return bool(await db.scalar(
            text('SELECT to_regclass(:name) IS NOT NULL'), {'name': name},
        ))

    async def _delete_by_thread(
        self, db: AsyncSession, table: str, thread_ids: list[str],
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

    # --------------------------------------------------------------------- run events

    async def _cleanup_run_events(self, cutoff: int, report: dict) -> None:
        terminal_runs = select(Run.id).where(Run.status.in_(TERMINAL_RUN_STATUSES))
        conditions = (
            RunEventRow.run_id.in_(terminal_runs),
            RunEventRow.create_time <= cutoff,
        )
        if self._dry_run:
            report['counts']['runEvents'] = await self._count(
                select(func.count()).select_from(RunEventRow).where(*conditions)
            )
            return
        report['counts']['runEvents'] = await self._delete_batches(
            RunEventRow, *conditions,
        )

    # ------------------------------------------------------------------ model calls

    async def _cleanup_model_calls(self, cutoff: int, report: dict) -> None:
        conditions = (ModelCall.create_time <= cutoff,)
        if self._dry_run:
            report['counts']['modelCalls'] = await self._count(
                select(func.count()).select_from(ModelCall).where(*conditions)
            )
            return
        report['counts']['modelCalls'] = await self._delete_batches(
            ModelCall, *conditions,
        )

    # --------------------------------------------------------------- security events

    async def _cleanup_security_events(self, cutoff: int, report: dict) -> None:
        conditions = (SecurityEvent.create_time <= cutoff,)
        if self._dry_run:
            report['counts']['securityEvents'] = await self._count(
                select(func.count()).select_from(SecurityEvent).where(*conditions)
            )
            return
        report['counts']['securityEvents'] = await self._delete_batches(
            SecurityEvent, *conditions,
        )

    # ------------------------------------------------------------- workspace / media

    async def _cleanup_workspace_files(self, cutoff: int, report: dict) -> None:
        conditions = (WorkspaceFile.create_time <= cutoff,)
        if self._dry_run:
            report['counts']['workspaceFiles'] = await self._count(
                select(func.count()).select_from(WorkspaceFile).where(*conditions)
            )
            return
        report['counts']['workspaceFiles'] = await self._delete_batches(
            WorkspaceFile, *conditions,
        )

    async def _cleanup_media_tasks(self, cutoff: int, report: dict) -> None:
        conditions = (MediaTask.create_time <= cutoff,)
        if self._dry_run:
            report['counts']['mediaTasks'] = await self._count(
                select(func.count()).select_from(MediaTask).where(*conditions)
            )
            return
        report['counts']['mediaTasks'] = await self._delete_batches(
            MediaTask, *conditions,
        )

    @staticmethod
    def _oss_conditions(cutoff: int):
        return [
            StoredFile.create_time <= cutoff,
            # Never drop bytes another live feature still points at. WorkspaceFile has no
            # ON DELETE action; the other FKs are SET NULL, but nulling them would orphan a
            # document/log a user still needs, so they protect the object entirely here.
            ~exists().where(WorkspaceFile.oss_id == StoredFile.id).correlate(StoredFile),
            ~exists().where(MediaTask.result_file_id == StoredFile.id).correlate(StoredFile),
            ~exists().where(KnowledgeDocument.oss_id == StoredFile.id).correlate(StoredFile),
            ~exists().where(
                SandboxExecution.logs_file_id == StoredFile.id
            ).correlate(StoredFile),
        ]

    async def _cleanup_oss(self, cutoff: int, report: dict) -> None:
        conditions = self._oss_conditions(cutoff)
        if self._dry_run:
            report['counts']['ossObjects'] = await self._count(
                select(func.count()).select_from(StoredFile).where(*conditions)
            )
            return

        try:
            storage = create_storage(self.settings)
        except PlatformError as exc:
            # External storage is not usable in this process. Do not delete rows: their
            # bytes would be orphaned. Log and skip the whole OSS slice for this run.
            report['skipped']['objectStorage'] = exc.code
            logger.warning(
                'retention skipped OSS object deletion: %s (%s)', exc.code, exc.message,
            )
            return

        same_backend = or_(
            StoredFile.platform.is_(None),
            StoredFile.platform == storage.platform,
        )
        report['skipped']['objectStoragePlatformMismatch'] = await self._count(
            select(func.count()).select_from(StoredFile).where(
                *conditions, ~same_backend,
            )
        )
        if report['skipped']['objectStoragePlatformMismatch']:
            logger.warning(
                'retention skipped %s OSS rows stored in a backend other than %s',
                report['skipped']['objectStoragePlatformMismatch'], storage.platform,
            )

        selected = [*conditions, same_backend]
        primary_key = StoredFile.__table__.primary_key.columns.values()[0]
        total = 0
        while True:
            async with self.database.sessions.begin() as db:
                rows = (await db.execute(
                    select(primary_key, StoredFile.object_key)
                    .where(*selected)
                    .order_by(primary_key)
                    .limit(self._batch)
                    .with_for_update(skip_locked=True)
                )).all()
                if not rows:
                    break
                ids = []
                for file_id, object_key in rows:
                    storage.delete(object_key)
                    ids.append(file_id)
                result = await db.execute(
                    delete(StoredFile).where(primary_key.in_(ids))
                )
                total += result.rowcount or 0
            if len(rows) < self._batch:
                break
        report['counts']['ossObjects'] = total

    async def _cleanup_workspaces(self, cutoff: int, report: dict) -> None:
        conditions = (
            Workspace.update_time <= cutoff,
            ~exists().where(WorkspaceFile.workspace_id == Workspace.id).correlate(Workspace),
        )
        if self._dry_run:
            report['counts']['workspaces'] = await self._count(
                select(func.count()).select_from(Workspace).where(*conditions)
            )
            return
        report['counts']['workspaces'] = await self._delete_batches(
            Workspace, *conditions,
        )


__all__ = [
    'BACKUP_SKIP_REASON',
    'DAY_MS',
    'RetentionCleanupService',
    'TERMINAL_RUN_STATUSES',
]
