"""Celery application for durable indexing jobs.

Redis is both broker and result backend. Jobs are acknowledged late and rejected when a
worker is lost, so an interrupted process hands the message back instead of dropping it;
prefetch is one so a single worker does not hoard jobs. Redelivery is safe because every
state transition is fenced by the attempt token (see ``app.jobs.leases``).
"""

from celery import Celery
from celery.schedules import crontab
from celery.signals import task_postrun, task_prerun, worker_process_init

from app.settings import Settings

settings = Settings()

celery_app = Celery(
    'langnexa',
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=['app.jobs.tasks'],
)

celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue='langnexa',
    task_track_started=True,
    broker_transport_options={
        'visibility_timeout': settings.job_visibility_timeout_seconds,
    },
    task_soft_time_limit=settings.job_soft_timeout_seconds,
    task_time_limit=settings.job_hard_timeout_seconds,
    timezone='UTC',
    enable_utc=True,
)

# A2: daily periodic retention cleanup. Beat only enqueues; the same `worker` service
# executes it. The task itself is a no-op unless LANGNEXA_RETENTION_ENABLED=true, so this
# schedule is always safe to load. Kept off CELERY_KINDS because it has no Job row.
celery_app.conf.beat_schedule = {
    'langnexa.retention_cleanup': {
        'task': 'langnexa.retention_cleanup',
        'schedule': crontab(hour=settings.retention_cleanup_hour_utc, minute=0),
        'options': {'queue': 'langnexa'},
    },
}

# Per-task token bookkeeping for the correlation contextvars. Celery runs
# ``task_prerun`` and ``task_postrun`` around the task body in the same worker
# thread, so the stored tokens can be reset safely.
_ACTIVE_TASKS: dict[str, tuple] = {}


def _bootstrap_worker() -> None:
    from app.observability.logging_context import install_logging_context
    from app.tenancy.setup import install_tenancy

    install_tenancy()
    install_logging_context()


@worker_process_init.connect
def _worker_process_init(**_kwargs) -> None:
    _bootstrap_worker()


@worker_process_init.connect
def _worker_ready(**_kwargs) -> None:
    _bootstrap_worker()


@task_prerun.connect
def _task_prerun(task_id=None, task=None, **_kwargs) -> None:
    from app.api.errors import request_id_context
    from app.observability.logging_context import job_id_context
    from app.tenancy.context import tenant_scope

    request = getattr(task, 'request', None)
    headers = getattr(request, 'headers', None) or {}
    organization_id = str(headers.get('organization_id') or '')
    request_id = str(headers.get('request_id') or '')
    job_id = str(headers.get('job_id') or '')

    scope = None
    if organization_id:
        scope = tenant_scope(organization_id)
        scope.__enter__()
    job_token = job_id_context.set(job_id) if job_id else None
    request_token = request_id_context.set(request_id) if request_id else None
    _ACTIVE_TASKS[task_id] = (scope, job_token, request_token)


@task_postrun.connect
def _task_postrun(task_id=None, **_kwargs) -> None:
    from app.api.errors import request_id_context
    from app.observability.logging_context import job_id_context

    entry = _ACTIVE_TASKS.pop(task_id, None)
    if entry is None:
        return
    scope, job_token, request_token = entry
    if request_token is not None:
        request_id_context.reset(request_token)
    if job_token is not None:
        job_id_context.reset(job_token)
    if scope is not None:
        scope.__exit__(None, None, None)
