"""A5: Celery worker isolation — registry, routing, inline fallback and compose.

These tests never touch a real broker or Redis. They assert the pieces A5 adds:
the heavy-task registry is importable, an enabled dispatcher only *enqueues* the heavy
kinds (never runs them in the API loop), a disabled dispatcher keeps the old inline path,
Celery eager mode actually triggers a task, and the compose file defines the worker service.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import app.auth.entities  # noqa: F401  registers organizations/users for create_all
from app.auth.entities import Account, Organization
from app.db import Base, Database
from app.jobs import tasks as celery_tasks
from app.jobs.dispatch import CELERY_KINDS, JobDispatcher
from app.jobs.entities import Job
from app.knowledge.indexing import JOB_KIND as INDEX_JOB_KIND
from app.knowledge.reparse import REPARSE_JOB_KIND
from app.media.service import MEDIA_JOB_KIND
from app.sandbox.service import SANDBOX_JOB_KIND
from app.settings import Settings

ORG = 'org_default'

# Only the tables this module touches. Importing ``app.jobs.dispatch`` also pulls in the
# media/sandbox services, which register *other* entities whose foreign keys point at
# tables this test never imports — so a blanket ``Base.metadata.create_all`` cannot
# resolve them. Creating just the job graph keeps the fixture independent of that noise.
TABLES = [Account.__table__, Organization.__table__, Job.__table__]

HEAVY_TASK_NAMES = {
    'langchat.index_document',
    'langchat.reparse_document',
    'langchat.generate_media',
    'langchat.run_sandbox',
}


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "celery.db"}',
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(
            lambda sync_conn: Base.metadata.create_all(sync_conn, tables=TABLES),
        )
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
    yield db, settings
    await db.close()


async def _add_jobs(db, specs: list[tuple[str, str]]) -> list[str]:
    async with db.sessions.begin() as session:
        for job_id, kind in specs:
            session.add(Job(
                id=job_id, organization_id=ORG, kind=kind,
                status='queued', payload='{}',
            ))
    return [job_id for job_id, _ in specs]


def _patch_enqueue(monkeypatch) -> dict:
    """Replace every heavy task's ``apply_async`` with a recorder, keyed by name."""
    calls: dict[str, dict] = {}

    def _recorder(name: str):
        def _record(args=None, **options):
            calls[name] = {'args': args, 'headers': options.get('headers')}
            return None

        return _record

    monkeypatch.setattr(celery_tasks.index_document, 'apply_async', _recorder('index'))
    monkeypatch.setattr(celery_tasks.reparse_document, 'apply_async', _recorder('reparse'))
    monkeypatch.setattr(celery_tasks.generate_media, 'apply_async', _recorder('media'))
    monkeypatch.setattr(celery_tasks.run_sandbox, 'apply_async', _recorder('sandbox'))
    return calls


def test_registry_lists_heavy_tasks_without_broker():
    assert CELERY_KINDS == frozenset({
        INDEX_JOB_KIND, REPARSE_JOB_KIND, MEDIA_JOB_KIND, SANDBOX_JOB_KIND,
    })
    # Importing the tasks module registers them on the app; no broker needed to inspect.
    assert HEAVY_TASK_NAMES <= set(celery_tasks.celery_app.tasks)


async def test_enabled_enqueues_heavy_kinds_and_never_runs_inline(database, monkeypatch):
    db, base = database
    settings = base.model_copy(update={'celery_enabled': True, 'jobs_inline_worker': False})
    calls = _patch_enqueue(monkeypatch)
    await _add_jobs(db, [
        ('j-index', INDEX_JOB_KIND),
        ('j-reparse', REPARSE_JOB_KIND),
        ('j-media', MEDIA_JOB_KIND),
        ('j-sandbox', SANDBOX_JOB_KIND),
        ('j-run', 'workflow.run'),  # non-heavy: stays on the reconciler, not Celery
    ])

    dispatcher = JobDispatcher(settings, db)
    await dispatcher.schedule(['j-index', 'j-reparse', 'j-media', 'j-sandbox', 'j-run'])

    assert set(calls) == {'index', 'reparse', 'media', 'sandbox'}
    assert calls['index']['args'] == ('j-index',)
    assert calls['reparse']['headers']['organization_id'] == ORG
    assert calls['sandbox']['headers']['job_id'] == 'j-sandbox'
    # The API loop must not spawn inline work for these kinds.
    assert dispatcher._tasks == set()


async def test_disabled_keeps_inline_behaviour_and_skips_celery(database, monkeypatch):
    db, base = database
    settings = base.model_copy(update={'celery_enabled': False, 'jobs_inline_worker': True})

    def _forbidden(*_args, **_options):
        raise AssertionError('celery task must not be enqueued when disabled')

    monkeypatch.setattr(celery_tasks.index_document, 'apply_async', _forbidden)
    monkeypatch.setattr(celery_tasks.reparse_document, 'apply_async', _forbidden)
    monkeypatch.setattr(celery_tasks.generate_media, 'apply_async', _forbidden)
    monkeypatch.setattr(celery_tasks.run_sandbox, 'apply_async', _forbidden)

    ran: list[str] = []

    async def _fake_run_job(self, job_id, worker_id='inline'):
        ran.append(job_id)
        return 'succeeded'

    monkeypatch.setattr(JobDispatcher, 'run_job', _fake_run_job)
    await _add_jobs(db, [('j-index', INDEX_JOB_KIND)])

    dispatcher = JobDispatcher(settings, db)
    await dispatcher.schedule(['j-index'])
    await dispatcher.drain()

    assert ran == ['j-index']


def test_always_eager_triggers_task(monkeypatch):
    recorded: list[str] = []

    async def _fake_index(job_id, worker_id, settings):
        recorded.append(job_id)
        return {'status': 'succeeded'}

    monkeypatch.setattr(celery_tasks, '_index_document', _fake_index)
    # ``monkeypatch`` cannot reliably undo a setattr on Celery's ``Settings`` object when
    # the key was not set explicitly (it deletes on teardown and raises), so save/restore
    # the two knobs by hand.
    conf = celery_tasks.celery_app.conf
    old_eager = conf.get('task_always_eager', False)
    old_propagates = conf.get('task_eager_propagates', False)
    conf.task_always_eager = True
    conf.task_eager_propagates = True
    try:
        celery_tasks.index_document.apply_async(('job-eager',))
    finally:
        conf.task_always_eager = old_eager
        conf.task_eager_propagates = old_propagates

    assert recorded == ['job-eager']


def test_compose_defines_celery_worker_service():
    root = Path(__file__).resolve().parents[3]
    text = (root / 'compose.yaml').read_text(encoding='utf-8')
    compose = yaml.safe_load(text)
    services = compose['services']

    assert 'worker' in services
    command = services['worker']['command']
    joined = ' '.join(str(part) for part in command)
    assert command[0] == 'celery'
    assert 'app.jobs.celery_app:celery_app' in joined
    assert 'worker' in command
    # The switch is documented in the compose template with the production default on.
    assert 'LANGCHAT_CELERY_ENABLED' in text
    assert '${LANGCHAT_CELERY_ENABLED:-true}' in text
