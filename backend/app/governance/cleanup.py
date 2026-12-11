"""``governance.retention.cleanup``: purge data past its retention window.

Security events are append-only *within* retention: nothing rewrites them, and this handler
deletes whole expired rows. Pending content reviews that nobody actioned are terminally
rejected when they expire — the encrypted payload is cleared, so the original never lingers
past the review window. Expired in-app notifications are removed as well.
"""

from __future__ import annotations

from sqlalchemy import delete, select

from app.auth.entities import now_ms
from app.governance.entities import ContentCheck, Notification, SecurityEvent
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.settings import Settings

RETENTION_JOB_KIND = 'governance.retention.cleanup'


class RetentionCleanupJobHandler:
    def __init__(self, settings: Settings, database):
        self.settings = settings
        self.database = database

    async def __call__(self, context: JobContext, database) -> JobResult:
        lease = leases.JobLease.from_context(context)
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if not leases.still_owned(job, lease):
                return JobResult(status='skipped')
            now = now_ms()
            event_result = await db.execute(delete(SecurityEvent).where(
                SecurityEvent.organization_id == context.organization_id,
                SecurityEvent.create_time
                < now - self.settings.security_event_retention_seconds * 1000,
            ))
            notification_result = await db.execute(delete(Notification).where(
                Notification.organization_id == context.organization_id,
                Notification.expires_at.is_not(None),
                Notification.expires_at < now,
            ))
            stale_reviews = list(await db.scalars(select(ContentCheck).where(
                ContentCheck.organization_id == context.organization_id,
                ContentCheck.status == 'PENDING_REVIEW',
                ContentCheck.create_time
                < now - self.settings.content_flag_retention_seconds * 1000,
            )))
            for review in stale_reviews:
                review.status = 'REJECTED'
                review.payload_ciphertext = None
                review.payload_key_version = None
                review.reviewed_at = now
            await db.flush()
            await leases.complete_job(db, lease)
        return JobResult(status='handled', detail={
            'securityEvents': event_result.rowcount or 0,
            'notifications': notification_result.rowcount or 0,
            'expiredReviews': len(stale_reviews),
        })
