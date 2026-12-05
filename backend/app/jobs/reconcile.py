"""Periodic job reconciliation and due-job execution.

A running job whose lease expired is requeued (or terminally failed after the maximum
number of attempts), and any due queued job is claimed and built. This is what recovers
work after a worker process is killed: the surviving process notices the expired lease
and takes over, while the dead worker's late writes are rejected by the attempt token.

Run it as its own process (``python -m app.jobs.reconcile``) or from a Celery beat
schedule; it is deliberately not started inside the API lifespan so the default local
setup stays at one API process.
"""

from __future__ import annotations

import asyncio
import logging

from app.billing.lifecycle import run_billing_tick
from app.db import Database
from app.files.factory import create_storage
from app.jobs import leases
from app.jobs.dispatch import JobDispatcher
from app.knowledge.indexing import IndexingService
from app.knowledge.ingest import enqueue_dirty_reparses
from app.knowledge.reparse import REPARSE_JOB_KIND, ReparseJobHandler
from app.observability.tenant_metrics import flush_tenant_metrics, purge_tenant_metrics
from app.settings import Settings
from app.tenancy.purge import PURGE_JOB_KIND, PurgeJobHandler

logger = logging.getLogger(__name__)


async def reconcile_once(
    settings: Settings, database: Database, worker_id: str = 'reconciler', limit: int = 1,
) -> tuple[list[str], int]:
    # Billing Wave 4-C: advance subscription lifecycles on the same durable cadence. The
    # tick elects one runner through the database watermark and is a no-op when not due,
    # so calling it from every reconciler is safe even with several processes.
    billing = await run_billing_tick(database, settings=settings)
    if billing.get('elected'):
        logger.info('billing tick: %s', billing)

    async with database.sessions.begin() as db:
        recovered = await leases.reconcile_jobs(
            db, stale_after_ms=settings.job_stale_seconds * 1000,
        )
        # A parser/model version change makes documents dirty; queue their reparses.
        await enqueue_dirty_reparses(db, settings, limit=max(1, limit))

    # Reparse first; its handler only queues the follow-up index job, which the index
    # runner below picks up on this tick (or the next one if it was just created).
    dispatcher = JobDispatcher(settings, database)
    dispatcher.registry.register(
        REPARSE_JOB_KIND,
        ReparseJobHandler(settings, database, create_storage(settings), schedule=None),
    )
    # Tenant purge is a durable, multi-step job; the standalone reconciler must be able to
    # resume it across ticks (the API process only runs jobs it schedules inline).
    dispatcher.registry.register(
        PURGE_JOB_KIND, PurgeJobHandler(settings, database),
    )
    reparsed = await dispatcher.run_due(worker_id, limit=limit)

    service = IndexingService(settings, database)
    results = await service.run_due(worker_id, limit=limit)

    # 5-C: drain buffered per-tenant metrics and prune expired windows. Neither a
    # flush failure nor a retention error may break job reconciliation.
    try:
        await flush_tenant_metrics(database)
    except Exception:
        logger.warning('tenant metric flush failed', exc_info=True)
    try:
        await purge_tenant_metrics(
            database, retention_days=settings.tenant_metrics_retention_days,
        )
    except Exception:
        logger.warning('tenant metric retention cleanup failed', exc_info=True)
    return recovered, len(reparsed) + len(results)


async def reconcile_loop(
    settings: Settings, database: Database, worker_id: str = 'reconciler',
) -> None:
    while True:
        try:
            await reconcile_once(settings, database, worker_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            # A not-yet-migrated schema or a transient database error must not kill the
            # loop; the next tick retries.
            logger.exception('job reconciliation failed')
        await asyncio.sleep(settings.job_reconcile_seconds)


async def _main() -> None:
    settings = Settings()
    database = Database(settings)
    try:
        await reconcile_loop(settings, database)
    finally:
        await database.close()


if __name__ == '__main__':
    asyncio.run(_main())
