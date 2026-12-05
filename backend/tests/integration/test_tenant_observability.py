"""Wave 5-C database-backed tests: per-tenant metric upsert, tenant overview scoping,
retention purge, and the Celery indexing task's tenant scope.

A throwaway SQLite database is created directly (no app lifespan) so the aggregation and
scoping behaviour is exercised against real SQL statements.
"""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

import app.main  # noqa: F401  registers every ORM table for create_all
from app.auth.entities import Organization, now_ms
from app.db import Base, Database
from app.jobs import tasks as job_tasks
from app.jobs.entities import Job
from app.observability import tenant_metrics
from app.observability.tenant_metrics import (
    flush_tenant_metrics,
    purge_tenant_metrics,
    record_tenant_metric,
    tenant_overview,
)
from app.settings import Settings
from app.tenancy.entities import TenantMetric

DAY_MS = 24 * 60 * 60 * 1000
NOW = now_ms()


def _day(value: int) -> int:
    return value - (value % DAY_MS)


async def _make_database(tmp_path, *org_ids: str):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "obs.db"}',
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with database.sessions.begin() as db:
        for org_id in org_ids:
            db.add(Organization(id=org_id, name=org_id, slug=org_id))
    return database


@pytest.fixture(autouse=True)
def _clear_buffer():
    tenant_metrics._BUFFER.clear()
    yield
    tenant_metrics._BUFFER.clear()


async def test_upsert_accumulates_across_flushes(tmp_path):
    database = await _make_database(tmp_path, 'org_a')
    window = _day(NOW)
    try:
        record_tenant_metric(
            'org_a', 'http_requests', window_kind='day',
            window_start=window, dimension_key='status_class=2xx',
        )
        await flush_tenant_metrics(database)
        record_tenant_metric(
            'org_a', 'http_requests', window_kind='day',
            window_start=window, dimension_key='status_class=2xx',
        )
        await flush_tenant_metrics(database)
        async with database.sessions() as session:
            value = await session.scalar(select(TenantMetric.value).where(
                TenantMetric.organization_id == 'org_a',
                TenantMetric.metric == 'http_requests',
            ))
        assert value == 2
    finally:
        await database.close()


async def test_overview_only_returns_current_org(tmp_path):
    database = await _make_database(tmp_path, 'org_a', 'org_b')
    window = _day(NOW)
    record_tenant_metric('org_a', 'http_requests', window_kind='day',
                         window_start=window, dimension_key='status_class=2xx', delta=5)
    record_tenant_metric('org_a', 'jobs', window_kind='day',
                         window_start=window, dimension_key='outcome=success', delta=2)
    record_tenant_metric('org_b', 'http_requests', window_kind='day',
                         window_start=window, dimension_key='status_class=5xx', delta=9)
    await flush_tenant_metrics(database)
    try:
        async with database.sessions() as session:
            a = await tenant_overview(session, SimpleNamespace(organization_id='org_a'))
            b = await tenant_overview(session, SimpleNamespace(organization_id='org_b'))
            c = await tenant_overview(session, SimpleNamespace(organization_id='org_c'))
        assert a['requestCount'] == 5
        assert a['jobSuccess'] == 2
        assert a['jobFailure'] == 0
        assert a['providerCalls'] == 0
        assert b['requestCount'] == 9
        assert b['errorRate'] == 1.0
        assert c['requestCount'] == 0
        assert c['jobSuccess'] == 0
    finally:
        await database.close()


async def test_purge_removes_old_windows(tmp_path):
    database = await _make_database(tmp_path, 'org_a')
    old = _day(NOW - 100 * DAY_MS)
    recent = _day(NOW)
    record_tenant_metric('org_a', 'http_requests', window_kind='day',
                         window_start=old, dimension_key='status_class=2xx')
    record_tenant_metric('org_a', 'http_requests', window_kind='day',
                         window_start=recent, dimension_key='status_class=2xx')
    await flush_tenant_metrics(database)
    try:
        removed = await purge_tenant_metrics(database, retention_days=30)
        assert removed == 1
        async with database.sessions() as session:
            windows = list(await session.scalars(select(TenantMetric.window_start)))
        assert windows == [recent]
    finally:
        await database.close()


async def test_index_document_runs_under_job_org(tmp_path, monkeypatch):
    database = await _make_database(tmp_path, 'org_a')
    async with database.sessions.begin() as db:
        job = Job(organization_id='org_a', kind='knowledge.index', payload='{}')
        db.add(job)
        await db.flush()
        job_id = job.id
    captured = {}

    class FakeService:
        def __init__(self, settings, db):
            self.db = db

        async def run_job(self, job_id, worker_id):
            from app.tenancy.context import current

            captured['org'] = current().organization_id
            return SimpleNamespace(status='handled', error=None, segments=3)

    monkeypatch.setattr(job_tasks, 'Database', lambda _settings: database)
    monkeypatch.setattr(job_tasks, 'IndexingService', FakeService)
    from app.tenancy.context import reset_context

    reset_context()
    result = await job_tasks._index_document(job_id, 'worker', Settings(_env_file=None))
    assert result['status'] == 'handled'
    assert captured['org'] == 'org_a'


async def test_index_document_refuses_foreign_job(tmp_path, monkeypatch):
    database = await _make_database(tmp_path, 'org_a', 'org_b')
    async with database.sessions.begin() as db:
        job = Job(organization_id='org_a', kind='knowledge.index', payload='{}')
        db.add(job)
        await db.flush()
        job_id = job.id
    called = {'ran': False}

    class FakeService:
        def __init__(self, settings, db):
            self.db = db

        async def run_job(self, job_id, worker_id):
            called['ran'] = True
            return SimpleNamespace(status='handled', error=None, segments=0)

    monkeypatch.setattr(job_tasks, 'Database', lambda _settings: database)
    monkeypatch.setattr(job_tasks, 'IndexingService', FakeService)
    from app.tenancy.context import set_context

    set_context('org_b', '')
    result = await job_tasks._index_document(job_id, 'worker', Settings(_env_file=None))
    assert result['status'] == 'skipped'
    assert called['ran'] is False
