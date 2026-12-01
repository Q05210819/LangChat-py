"""Post-commit delivery of queued jobs.

The job row is the durable fact; delivery is best-effort. With Celery enabled the task is
sent to Redis after the API transaction commits. Without Redis (the local default) the
job runs in the API process as a background task with concurrency one, which keeps the
default deployment to a single worker and no extra components.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

from app.db import Database
from app.knowledge.indexing import IndexingService
from app.settings import Settings

logger = logging.getLogger(__name__)


class JobDispatcher:
    def __init__(self, settings: Settings, database: Database, client_factory=None):
        self.settings = settings
        self.database = database
        self.client_factory = client_factory or httpx.AsyncClient
        self._tasks: set[asyncio.Task] = set()

    def schedule(self, job_ids: list[str]) -> None:
        if not job_ids:
            return
        if self.settings.celery_enabled:
            from app.jobs.tasks import index_document

            for job_id in job_ids:
                index_document.delay(job_id)
            return
        if not self.settings.jobs_inline_worker:
            return
        for job_id in job_ids:
            task = asyncio.create_task(self._run_inline(job_id))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _run_inline(self, job_id: str) -> None:
        try:
            service = IndexingService(
                self.settings, self.database, client_factory=self.client_factory,
            )
            await service.run_job(job_id, 'inline')
        except Exception:
            # The lease expires and the reconciler retries; never crash the API process.
            logger.exception('inline index job %s failed', job_id)

    async def drain(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
