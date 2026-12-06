"""Post-commit delivery of queued jobs.

The job row is the durable fact; delivery is best-effort. The dispatcher claims the row,
reads ``kind`` and routes it through the :class:`~app.jobs.registry.JobRegistry`. With
Celery enabled, the heavy kinds listed in ``CELERY_KINDS`` (knowledge index / reparse,
media generation, sandbox execution) go to the task queue; other kinds fall back to the
inline worker so a long-running run is never handed to an indexing-only task. Without
Redis (the local default) every job runs in the API process under a concurrency semaphore.

An unregistered kind is failed permanently with ``JOB_KIND_UNSUPPORTED``: silently
dropping it would leave the resource (a run, a generation) stuck forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

import httpx
from sqlalchemy import select, update

from app.api.errors import PlatformError, request_id_context
from app.auth.entities import Organization, now_ms
from app.billing import entitlements, limiter
from app.billing.entities import METRIC_JOB_CONCURRENCY, OVERAGE_HARD_BLOCK
from app.db import Database
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JOB_KIND_UNSUPPORTED, JobContext, JobRegistry
from app.knowledge.indexing import JOB_KIND as INDEX_JOB_KIND
from app.knowledge.reparse import REPARSE_JOB_KIND
from app.media.service import MEDIA_JOB_KIND
from app.observability.metrics import inc_counter, observe_histogram
from app.observability.tenant_metrics import record_tenant_metric
from app.sandbox.service import SANDBOX_JOB_KIND
from app.settings import Settings
from app.tenancy import context as tenancy
from app.tenancy.entities import LIFECYCLE_ACTIVE
from app.tenancy.purge import PURGE_JOB_KIND

logger = logging.getLogger(__name__)

CELERY_KINDS = frozenset({
    INDEX_JOB_KIND, REPARSE_JOB_KIND, MEDIA_JOB_KIND, SANDBOX_JOB_KIND,
})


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
        # Per-organization slots for the Redis-less fallback; every access happens on
        # the one event loop without an intervening await, so no lock is needed.
        self._org_active: dict[str, int] = {}

    async def schedule(self, job_ids: list[str]) -> None:
        if not job_ids:
            return
        tenant = tenancy.current()
        scoped = tenant is not None and not tenant.is_bypass
        kinds: dict[str, str] = {}
        organizations: dict[str, str] = {}
        if self.settings.celery_enabled or scoped:
            query = select(Job.id, Job.kind, Job.organization_id).where(
                Job.id.in_(job_ids)
            )
            if scoped:
                # A request may only kick off its own tenant's jobs.
                query = query.where(Job.organization_id == tenant.organization_id)
            async with self.database.sessions() as db:
                rows = list(await db.execute(query))
            kinds = {row.id: row.kind for row in rows}
            organizations = {row.id: row.organization_id for row in rows}
            if scoped:
                foreign = [job_id for job_id in job_ids if job_id not in kinds]
                if foreign:
                    logger.warning('refusing to schedule jobs outside the tenant: %s', foreign)
                job_ids = [job_id for job_id in job_ids if job_id in kinds]
        if self.settings.celery_enabled:
            from app.jobs import tasks as celery_tasks

            task_for_kind = {
                INDEX_JOB_KIND: celery_tasks.index_document,
                REPARSE_JOB_KIND: celery_tasks.reparse_document,
                MEDIA_JOB_KIND: celery_tasks.generate_media,
                SANDBOX_JOB_KIND: celery_tasks.run_sandbox,
            }
            remaining: list[str] = []
            for job_id in job_ids:
                task = task_for_kind.get(kinds.get(job_id))
                if task is not None:
                    # Correlation ids travel as message headers so the worker can set
                    # the tenant/request/job contextvars before running the task.
                    # ``apply_async`` (not ``delay``) is required here: only
                    # ``apply_async`` accepts ``headers`` as a message option; ``delay``
                    # would forward them as a task keyword argument instead.
                    task.apply_async((job_id,), headers={
                        'organization_id': organizations.get(job_id, ''),
                        'request_id': request_id_context.get() or '',
                        'job_id': job_id,
                    })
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
        organization_id = await self._job_organization(job_id)
        if organization_id is None:
            return None
        limit = await self._job_concurrency_limit(organization_id)
        if not limit:
            return await self._claim_and_execute(job_id, worker_id)
        try:
            async with self._org_slot(organization_id, limit):
                return await self._claim_and_execute(job_id, worker_id)
        except PlatformError as exc:
            if exc.code != 'JOBADMISSION_EXCEEDED':
                raise
            # The plan's job_concurrency is full. Leave the job queued rather than
            # claiming and failing it: a denied admission must not burn an attempt,
            # and the reconciler retries it once a slot frees up.
            logger.info(
                'organization %s has no free job slot; leaving %s queued',
                organization_id, job_id,
            )
            return None

    async def _job_organization(self, job_id: str) -> str | None:
        """Resolve the job's tenant, refusing a row outside the caller's tenant."""
        async with self.database.sessions() as db:
            tenant = tenancy.current()
            row = (await db.execute(
                select(Job.organization_id).where(Job.id == job_id)
            )).first()
            if row is None:
                return None
            if (
                tenant is not None and not tenant.is_bypass
                and row.organization_id != tenant.organization_id
            ):
                logger.warning('refusing to run job %s outside its tenant', job_id)
                return None
            return row.organization_id

    async def _job_concurrency_limit(self, organization_id: str) -> int:
        """The plan's ``job_concurrency`` HARD limit; ``0`` means unbounded."""
        async with self.database.sessions() as db:
            plan = await entitlements.resolve_plan(db, organization_id)
            quota = await entitlements.get_quota(db, plan, METRIC_JOB_CONCURRENCY)
        if (
            quota is None
            or quota.overage_policy != OVERAGE_HARD_BLOCK
            or int(quota.limit_value) < 0
        ):
            return 0
        return int(quota.limit_value)

    @asynccontextmanager
    async def _org_slot(self, organization_id: str, limit: int) -> AsyncIterator[None]:
        """Hold one organization job slot (distributed when a lease store exists)."""
        if limiter.lease_store_configured():
            async with limiter.job_admission_slot(
                organization_id=organization_id, limit=limit,
            ):
                yield
            return
        active = self._org_active.get(organization_id, 0)
        if active >= limit:
            raise PlatformError(
                'JOBADMISSION_EXCEEDED', '该组织的并发任务数已达上限', 429,
            )
        self._org_active[organization_id] = active + 1
        try:
            yield
        finally:
            remaining = self._org_active.get(organization_id, 1) - 1
            if remaining > 0:
                self._org_active[organization_id] = remaining
            else:
                self._org_active.pop(organization_id, None)

    async def _claim_and_execute(self, job_id: str, worker_id: str) -> str | None:
        lease_ms = self.settings.job_lease_seconds * 1000
        async with self.database.sessions.begin() as db:
            tenant = tenancy.current()
            if tenant is not None and not tenant.is_bypass:
                # Re-checked under the claim transaction: the caller in another tenant
                # can neither run nor disturb this job; the reconciler picks it up.
                owner = await db.scalar(select(Job.organization_id).where(Job.id == job_id))
                if owner != tenant.organization_id:
                    logger.warning('refusing to run job %s outside its tenant', job_id)
                    return None
            job = await db.get(Job, job_id)
            if job is None:
                return None
            # Lifecycle gate at dispatch time: an organization that is DEACTIVATED or
            # PENDING_DELETION must not spend on any job except its own purge. Such a
            # queued job is failed rather than retried, so it never burns the plan's
            # concurrency forever. The purge kind is exempt because it must run to
            # completion even while the organization is pending deletion.
            if job.kind != PURGE_JOB_KIND:
                lifecycle_state = await db.scalar(
                    select(Organization.lifecycle_state).where(
                        Organization.id == job.organization_id,
                    ),
                )
                if lifecycle_state != LIFECYCLE_ACTIVE:
                    await db.execute(update(Job).where(Job.id == job_id).values(
                        status='failed', error='ORGANIZATION_INACTIVE',
                    ))
                    return None
            lease = await leases.claim_job(db, job_id, worker_id, lease_ms=lease_ms)
            if lease is None:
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
        started = time.perf_counter()
        try:
            with tenancy.tenant_scope(context.organization_id):
                result = await handler(context, self.database)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception('job %s (%s) failed', job_id, context.kind)
            self._record_job_metrics(
                context.organization_id, context.kind, started, 'error',
            )
            async with self.database.sessions.begin() as db:
                await leases.fail_job(db, lease, str(exc) or type(exc).__name__)
            return 'failed'
        finally:
            keep_alive.cancel()
            with suppress(asyncio.CancelledError):
                await keep_alive

        if result.status == 'handled':
            self._record_job_metrics(
                context.organization_id, context.kind, started, 'success',
            )
            return 'handled'
        outcome = 'skipped' if result.status == 'skipped' else (
            'error' if result.status == 'failed' else 'success'
        )
        self._record_job_metrics(
            context.organization_id, context.kind, started, outcome,
        )
        async with self.database.sessions.begin() as db:
            await leases.complete_job(db, lease, progress=result.progress)
        return result.status

    def _record_job_metrics(
        self, organization_id: str, kind: str, started: float, outcome: str,
    ) -> None:
        """Additive Job metrics: global low-cardinality plus per-tenant counts."""
        duration = time.perf_counter() - started
        labels = {'job_kind': kind, 'outcome': outcome}
        inc_counter('jobs_total', labels)
        observe_histogram('job_duration_seconds', duration, labels)
        if outcome in ('success', 'error'):
            now = now_ms()
            record_tenant_metric(
                organization_id, 'jobs',
                window_kind='day',
                window_start=now - (now % (24 * 60 * 60 * 1000)),
                dimension_key=f'outcome={outcome}',
            )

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
