"""Celery application for durable indexing jobs.

Redis is both broker and result backend. Jobs are acknowledged late and rejected when a
worker is lost, so an interrupted process hands the message back instead of dropping it;
prefetch is one so a single worker does not hoard jobs. Redelivery is safe because every
state transition is fenced by the attempt token (see ``app.jobs.leases``).
"""

from celery import Celery

from app.settings import Settings

settings = Settings()

celery_app = Celery(
    'langchat',
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=['app.jobs.tasks'],
)

celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue='langchat',
    task_track_started=True,
    broker_transport_options={
        'visibility_timeout': settings.job_visibility_timeout_seconds,
    },
    task_soft_time_limit=settings.job_soft_timeout_seconds,
    task_time_limit=settings.job_hard_timeout_seconds,
    timezone='UTC',
    enable_utc=True,
)
