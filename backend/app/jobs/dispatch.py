"""Post-commit delivery of queued jobs.

The job row is the durable fact; delivery is best-effort. The dispatcher claims the row,
reads ``kind`` and routes it through the :class:`~app.jobs.registry.JobRegistry`. With
Celery enabled, kinds listed in ``CELERY_KINDS`` go to the task queue; other kinds fall
back to the inline worker so a long-running run is never handed to an indexing-only task.
Without Redis (the local default) every job runs in the API process under a concurrency
semaphore.

An unregistered kind is failed permanently with ``JOB_KIND_UNSUPPORTED``: silently
dropping it would leave the resource (a run, a generation) stuck forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress

import httpx
from sqlalchemy import select

from app.auth.entities import now_ms
from app.db import Database
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JOB_KIND_UNSUPPORTED, JobContext, JobRegistry
from app.knowledge.indexing import JOB_KIND as INDEX_JOB_KIND
from app.settings import Settings
from app.tenancy import context as tenancy

logger = logging.getLogger(__name__)

CELERY_KINDS = frozenset({INDEX_JOB_KIND})


def parse_payload(raw: str | None) -> dict:
    try:
        value = json.loads(raw or '{}')
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class JobDispatcher:
    def __init__(
        self, settings: Settings, database: Database, client_factory=None,
        registry: JobRegistry | None = None,
    ):
        self.settings = settings
        self.database = database
        self.client_factory = client_factory or httpx.AsyncClient
        self.registry = registry if registry is not None else JobRegistry()
        self._semaphore = asyncio.Semaphore(settings.job_inline_concurrency)
        self._tasks: set[asyncio.Task] = set()

    async def schedule(self, job_ids: list[str]) -> None:
        if not job_ids:
            return
        tenant = tenancy.current()
        scoped = tenant is not None and not tenant.is_bypass
        kinds: dict[str, str] = {}
        if self.settings.celery_enabled or scoped:
            query = select(Job.id, Job.kind).where(Job.id.in_(job_ids))
            if scoped:
                # A request may only kick off its own tenant's jobs.
                query = query.where(Job.organization_id == tenant.organization_id)
            async with self.database.sessions() as db:
                rows = list(await db.execute(query))
            kinds = {row.id: row.kind for row in rows}
            if scoped:
                foreign = [job_id for job_id in job_ids if job_id not in kinds]
                if foreign:
                    logger.warning('refusing to schedule jobs outside the tenant: %s', foreign)
                job_ids = [job_id for job_id in job_ids if job_id in kinds]
        if self.settings.celery_enabled:
            remaining: list[str] = []
            for job_id in job_ids:
                kind = kinds.get(job_id)
                if kind in CELERY_KINDS:
                    from app.jobs.tasks import index_document

                    index_document.delay(job_id)
                else:
                    remaining.append(job_id)
            if remaining:
                logger.warning(
                    'celery 未配置 kind %s，改为进程内执行',
                    sorted({kinds.get(job_id) for job_id in remaining}),
                )
            job_ids = remaining
        if not self.settings.jobs_inline_worker:
            return
        for job_id in job_ids:
            task = asyncio.create_task(self._run_inline(job_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run_inline(self, job_id: str) -> None:
        async with self._semaphore:
            try:
                await self.run_job(job_id, 'inline')
            except Exception:
                # The lease expires and the reconciler retries; never crash the API process.
                logger.exception('inline job %s failed', job_id)

    async def run_job(self, job_id: str, worker_id: str = 'inline') -> str | None:
        """Claim and execute one job. Returns the terminal status, or ``None`` if lost."""
        lease_ms = self.settings.job_lease_seconds * 1000
        async with self.database.sessions.begin() as db:
            tenant = tenancy.current()
            if tenant is not None and not tenant.is_bypass:
                # Checked before claiming, so a caller in another tenant can neither
                # run nor disturb this job; the reconciler picks it up as usual.
                owner = await db.scalar(select(Job.organization_id).where(Job.id == job_id))
                if owner != tenant.organization_id:
                    logger.warning('refusing to run job %s outside its tenant', job_id)
                    return None
            lease = await leases.claim_job(db, job_id, worker_id, lease_ms=lease_ms)
            if lease is None:
                return None
            job = await db.get(Job, job_id)
            if job is None:
                return None
            context = JobContext(
                job_id=job.id,
                organization_id=job.organization_id,
                kind=job.kind,
                payload=parse_payload(job.payload),
                attempt=lease.attempt,
                worker_id=worker_id,
                attempt_token=lease.attempt_token,
                deadline=now_ms() + self.settings.job_hard_timeout_seconds * 1000,
            )

        handler = self.registry.get(context.kind)
        if handler is None:
            async with self.database.sessions.begin() as db:
                await leases.fail_job(
                    db, lease,
                    f'不支持的任务类型: {context.kind}', permanent=True,
                )
            return JOB_KIND_UNSUPPORTED

        keep_alive = asyncio.create_task(self._keep_alive(lease))
        try:
            with tenancy.tenant_scope(context.organization_id):
                result = await handler(context, self.database)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception('job %s (%s) failed', job_id, context.kind)
            async with self.database.sessions.begin() as db:
                await leases.fail_job(db, lease, str(exc) or type(exc).__name__)
            return 'failed'
        finally:
            keep_alive.cancel()
            with suppress(asyncio.CancelledError):
                await keep_alive

        if result.status == 'handled':
            return 'handled'
        async with self.database.sessions.begin() as db:
            await leases.complete_job(db, lease, progress=result.progress)
        return result.status

    async def run_due(self, worker_id: str = 'reconciler', limit: int = 10) -> list[str]:
        """Claim and execute due queued jobs of every registered kind."""
        kinds = self.registry.kinds
        if not kinds:
            return []
        # The reconciler serves every tenant: it scans the queue cross-tenant and
        # each job then runs under its own organization (see ``run_job``).
        with tenancy.tenant_bypass('job reconciler: scan due jobs of all tenants'):
            async with self.database.sessions() as db:
                job_ids = list(await db.scalars(select(Job.id).where(
                    Job.kind.in_(kinds),
                    Job.status == 'queued',
                    Job.available_at <= now_ms(),
                ).order_by(Job.available_at, Job.create_time).limit(limit)))
        results: list[str] = []
        for job_id in job_ids:
            with tenancy.tenant_bypass('job reconciler: claim a due job'):
                status = await self.run_job(job_id, worker_id)
            if status is not None:
                results.append(status)
        return results

    async def _keep_alive(self, lease: leases.JobLease) -> None:
        interval = self.settings.job_heartbeat_seconds
        lease_ms = self.settings.job_lease_seconds * 1000
        while True:
            await asyncio.sleep(interval)
            async with self.database.sessions.begin() as db:
                if not await leases.heartbeat(db, lease, lease_ms=lease_ms):
                    return

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
