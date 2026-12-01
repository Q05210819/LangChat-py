"""Lease primitives for durable jobs.

Every state transition is a conditional UPDATE on ``(id, status, attempt_token)``; the
row count decides whether this worker still owns the job. That is what fences a worker
that resumes after its lease was recovered: its token no longer matches, so heartbeat,
completion and failure are all rejected instead of resurrecting stale work.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.jobs.entities import Job

DEFAULT_LEASE_MS = 120_000
DEFAULT_STALE_MS = 60_000
LEASE_ERROR = '任务租约已过期，达到最大重试次数'


@dataclass(frozen=True)
class JobLease:
    job_id: str
    attempt: int
    attempt_token: str
    worker_id: str


def _owned(lease: JobLease):
    return (
        Job.id == lease.job_id,
        Job.status == 'running',
        Job.attempt_token == lease.attempt_token,
    )


async def claim_job(
    db: AsyncSession, job_id: str, worker_id: str, *,
    lease_ms: int = DEFAULT_LEASE_MS,
) -> JobLease | None:
    """Atomically move a due queued job to running and mint a fresh attempt token."""
    now = now_ms()
    token = uuid4().hex
    result = await db.execute(
        update(Job)
        .where(Job.id == job_id, Job.status == 'queued', Job.available_at <= now)
        .values(
            status='running',
            attempt=Job.attempt + 1,
            attempt_token=token,
            worker_id=worker_id,
            lease_expires_at=now + lease_ms,
            progress=0,
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        return None
    job = await db.get(Job, job_id, populate_existing=True)
    if job is None:
        return None
    return JobLease(
        job_id=job.id, attempt=job.attempt, attempt_token=token, worker_id=worker_id,
    )


async def heartbeat(
    db: AsyncSession, lease: JobLease, *, lease_ms: int = DEFAULT_LEASE_MS,
) -> bool:
    result = await db.execute(
        update(Job)
        .where(*_owned(lease))
        .values(lease_expires_at=now_ms() + lease_ms)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def complete_job(db: AsyncSession, lease: JobLease, *, progress: int = 100) -> bool:
    result = await db.execute(
        update(Job)
        .where(*_owned(lease))
        .values(
            status='succeeded',
            attempt_token=None,
            worker_id=None,
            lease_expires_at=None,
            progress=progress,
            error=None,
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def fail_job(
    db: AsyncSession, lease: JobLease, error: str, *, permanent: bool = False,
) -> bool:
    """Permanent failures stop; retryable ones go back to the queue for another attempt."""
    message = (error or '任务执行失败')[:2000]
    if permanent:
        values = {
            'status': 'failed', 'attempt_token': None, 'worker_id': None,
            'lease_expires_at': None, 'error': message,
        }
    else:
        values = {
            'status': 'queued', 'attempt_token': None, 'worker_id': None,
            'lease_expires_at': None, 'available_at': now_ms(), 'error': message,
        }
    result = await db.execute(
        update(Job)
        .where(*_owned(lease))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def reconcile_jobs(
    db: AsyncSession, *, stale_after_ms: int = DEFAULT_STALE_MS,
) -> list[str]:
    """Requeue (or terminally fail) jobs whose running lease expired.

    Returns the job ids that changed so callers can log/observe recovery without
    guessing. Jobs that never started are untouched: they stay queued for a normal claim.
    """
    threshold = now_ms() - stale_after_ms
    rows = list(await db.scalars(select(Job).where(
        Job.status == 'running',
        Job.lease_expires_at.is_not(None),
        Job.lease_expires_at <= threshold,
    )))
    recovered: list[str] = []
    for job in rows:
        if (job.attempt or 0) >= (job.max_attempts or 1):
            job.status = 'failed'
            job.error = LEASE_ERROR
        else:
            job.status = 'queued'
            job.available_at = now_ms()
            job.error = '任务租约过期，已重新排队'
        job.attempt_token = None
        job.worker_id = None
        job.lease_expires_at = None
        recovered.append(job.id)
    await db.flush()
    return recovered
