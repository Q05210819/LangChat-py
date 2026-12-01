"""Celery entry point for one indexing job.

The task builds its own engine and session because a Celery worker process has no FastAPI
lifespan. psycopg's async driver cannot run on the Windows Proactor loop, so the same
Selector policy used by Alembic is applied here. Delivery is only a hint: the job is
claimed atomically, and a redelivered or late message simply loses the claim.
"""

from __future__ import annotations

import asyncio
import sys

from app.db import Database
from app.jobs.celery_app import celery_app
from app.knowledge.indexing import IndexingService
from app.settings import Settings


def run_async(coroutine):
    loop_factory = asyncio.SelectorEventLoop if sys.platform == 'win32' else None
    return asyncio.run(coroutine, loop_factory=loop_factory)


async def _index_document(job_id: str, worker_id: str, settings: Settings) -> dict:
    database = Database(settings)
    try:
        service = IndexingService(settings, database)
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


@celery_app.task(name='langchat.index_document', bind=True)
def index_document(self, job_id: str) -> dict:
    settings = Settings()
    worker_id = (self.request.hostname or 'celery')[:100]
    return run_async(_index_document(job_id, worker_id, settings))
