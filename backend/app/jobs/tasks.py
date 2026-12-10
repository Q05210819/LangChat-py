"""Celery entry points for the heavy jobs pulled out of the API process (A5).

A Celery worker process has no FastAPI lifespan, so every task builds its own engine. The
indexing task drives :class:`IndexingService` directly (it claims its own lease); the
reparse / media / sandbox tasks go through :func:`build_worker_dispatcher`, which rebuilds
the same kind-registry the API uses so the dispatcher owns the lease, the tenant scope and
the terminal state exactly as it does inline.

psycopg's async driver cannot run on the Windows Proactor loop, so the same Selector policy
used by Alembic is applied here. Delivery is only a hint: the job is claimed atomically and a
redelivered or late message simply loses the claim, so at-least-once delivery is safe.
"""

from __future__ import annotations

import asyncio
import logging
import sys

from sqlalchemy import select

from app.db import Database
from app.jobs.celery_app import celery_app
from app.jobs.entities import Job
from app.knowledge.indexing import IndexingService
from app.retention.cleanup import RetentionCleanupService
from app.settings import Settings
from app.tenancy import context as tenancy

logger = logging.getLogger(__name__)


def run_async(coroutine):
    loop_factory = asyncio.SelectorEventLoop if sys.platform == 'win32' else None
    return asyncio.run(coroutine, loop_factory=loop_factory)


async def _run_registered_job(job_id: str, worker_id: str, settings: Settings) -> dict:
    """Claim and execute one job through the worker kind-registry (any heavy kind)."""
    from app.jobs.worker import build_worker_dispatcher

    database = Database(settings)
    try:
        dispatcher = build_worker_dispatcher(settings, database)
        status = await dispatcher.run_job(job_id, worker_id)
        return {'status': status}
    finally:
        await database.close()


async def _index_document(job_id: str, worker_id: str, settings: Settings) -> dict:
    database = Database(settings)
    try:
        caller = tenancy.current()
        # Resolve the job's organization under an explicit bypass: the worker has no
        # request tenant yet. Every row read afterwards is scoped to that organization.
        with tenancy.tenant_bypass('celery index task: resolve the job organization'):
            async with database.sessions() as db:
                organization_id = await db.scalar(
                    select(Job.organization_id).where(Job.id == job_id)
                )
        if organization_id is None:
            return {'status': 'skipped', 'reason': 'job not found'}
        if (
            caller is not None and not caller.is_bypass
            and caller.organization_id != organization_id
        ):
            logger.warning('refusing to run job %s outside its tenant', job_id)
            return {'status': 'skipped', 'reason': 'job belongs to another organization'}
        service = IndexingService(settings, database)
        with tenancy.tenant_scope(organization_id, account_id=''):
            result = await service.run_job(job_id, worker_id)
        if result is None:
            return {'status': 'skipped', 'reason': 'claimed by another worker'}
        return {
            'status': result.status,
            'error': result.error,
            'segments': result.segments,
        }
    finally:
        await database.close()


@celery_app.task(name='langnexa.index_document', bind=True)
def index_document(self, job_id: str) -> dict:
    settings = Settings()
    worker_id = (self.request.hostname or 'celery')[:100]
    return run_async(_index_document(job_id, worker_id, settings))


@celery_app.task(name='langnexa.reparse_document', bind=True)
def reparse_document(self, job_id: str) -> dict:
    settings = Settings()
    worker_id = (self.request.hostname or 'celery')[:100]
    return run_async(_run_registered_job(job_id, worker_id, settings))


@celery_app.task(name='langnexa.generate_media', bind=True)
def generate_media(self, job_id: str) -> dict:
    settings = Settings()
    worker_id = (self.request.hostname or 'celery')[:100]
    return run_async(_run_registered_job(job_id, worker_id, settings))


@celery_app.task(name='langnexa.run_sandbox', bind=True)
def run_sandbox(self, job_id: str) -> dict:
    settings = Settings()
    worker_id = (self.request.hostname or 'celery')[:100]
    return run_async(_run_registered_job(job_id, worker_id, settings))


async def _retention_cleanup(settings: Settings) -> dict:
    database = Database(settings)
    try:
        service = RetentionCleanupService(settings, database)
        # The service is a no-op returning ``{'status': 'disabled'}`` when the master
        # switch is off, so the beat task is safe to schedule unconditionally.
        return await service.run()
    finally:
        await database.close()


@celery_app.task(name='langnexa.retention_cleanup', bind=True)
def retention_cleanup(self) -> dict:
    settings = Settings()
    return run_async(_retention_cleanup(settings))


