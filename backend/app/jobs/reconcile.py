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

from app.db import Database
from app.jobs import leases
from app.knowledge.indexing import IndexingService
from app.settings import Settings

logger = logging.getLogger(__name__)


async def reconcile_once(
    settings: Settings, database: Database, worker_id: str = 'reconciler', limit: int = 1,
) -> tuple[list[str], int]:
    async with database.sessions.begin() as db:
        recovered = await leases.reconcile_jobs(
            db, stale_after_ms=settings.job_stale_seconds * 1000,
        )
    service = IndexingService(settings, database)
    results = await service.run_due(worker_id, limit=limit)
    return recovered, len(results)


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
