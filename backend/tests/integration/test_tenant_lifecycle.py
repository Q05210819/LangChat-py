"""SaaS Wave 5 acceptance matrix: tenant lifecycle, purge, export and erasure.

Everything runs on SQLite with the real application wiring. External object storage and
vector backends are not configured in these tests; the purge steps therefore exercise
their no-work path (no ``aigc_oss`` / ``aigc_index_generation`` rows), so no network or
credential is involved. The Wave 4 SUSPENDED regression is asserted here because the
lifecycle gate must never be confused with billing status.
"""

import json
import secrets
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import Delete, event, func, select, text

import app.main  # noqa: F401  (register every ORM model before create_all)
from app.agents.entities import Agent
from app.api.errors import PlatformError
from app.auth.entities import (
    Account,
    Organization,
    Session,
    User,
    UserOrganization,
    now_ms,
)
from app.auth.seed import BOOTSTRAP_ADMIN_USER_ID, seed
from app.billing import entitlements
from app.billing.entities import Plan, PlanQuota, Subscription
from app.db import Base
from app.jobs.entities import Job
from app.jobs.registry import JobContext
from app.main import create_app
from app.memory.entities import Memory
from app.runtime.entities import Conversation, Message, Run, RunCheckpointRef
from app.settings import Settings
from app.tenancy.account_export import account_export_table_names
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import (
    DELETION_CANCELED,
    DELETION_COMPLETED,
    DELETION_FAILED,
    DELETION_SCHEDULED,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_DEACTIVATED,
    LIFECYCLE_PENDING_DELETION,
    CheckpointThread,
    DataSubjectRequest,
    TenantDeletion,
    TenantDeletionStep,
    TenantLifecycleEvent,
)
from app.tenancy.export import ALEMBIC_REVISION, export_stream
from app.tenancy.purge import (
    KEEP_TABLES,
    PURGE_JOB_KIND,
    STEP_FUNCTIONS,
    STEP_ORDER,
    PurgeContext,
    PurgeJobHandler,
)

DAY = 86_400_000
BASE = 1_700_000_000_000
EXPORT_SECRET = '[REDACTED]'


@pytest.fixture
async def lifecycle_app(tmp_path):
    password = secrets.token_urlsafe(20)
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "lifecycle.db"}',
        bootstrap_admin_password=SecretStr(password),
        rate_limit_enabled=False,
        billing_provider='fake',
        billing_webhook_secret=SecretStr('webhook-test-secret'),
        # A large step budget keeps the purge within one handler invocation in tests.
        tenant_purge_step_budget_seconds=600,
        tenant_deletion_grace_days=30,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        database = app.state.database
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await seed(db, settings)
            _seed_suspended_subscription(db, settings.default_organization_id)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test',
        ) as client:
            yield client, database, settings, password
    await app.state.database.close()


def _seed_suspended_subscription(db, organization_id: str) -> None:
    # Wave 4 scenario: billing status SUSPENDED, lifecycle state untouched (ACTIVE).
    db.add(Plan(id='plan_pro', code='PRO', name='Pro', price=0))
    db.add(PlanQuota(
        plan_id='plan_pro', metric='run', limit_value=1000,
        window_kind='MONTH', overage_policy='HARD_BLOCK',
    ))
    db.add(Subscription(
        organization_id=organization_id, plan_id='plan_pro', status='SUSPENDED',
        current_period_start=BASE, current_period_end=BASE + 30 * DAY,
    ))


async def _login(client, password: str, slug: str | None = None):
    payload = {'username': 'admin', 'password': password}
    if slug is not None:
        payload['organizationSlug'] = slug
    response = await client.post('/api/v1/auth/login', json=payload)
    assert response.status_code == 200, response.text
    data = response.json()['data']
    return {'Authorization': data['tokenValue']}, data


async def _switch(client, headers, slug: str, organization_id: str):
    response = await client.post(
        '/api/v1/auth/switch-organization', headers=headers,
        json={'organizationSlug': slug},
    )
    assert response.status_code == 200, response.text
    assert response.json()['data']['tenantId'] == organization_id


async def _admin_account_id(database) -> str:
    async with database.sessions() as db:
        user = await db.get(User, BOOTSTRAP_ADMIN_USER_ID)
        assert isinstance(await db.get(Account, user.account_id), Account)
        return user.account_id


async def _seed_account_content(database, organization_id: str) -> dict[str, str]:
    """Create a tiny owned graph so export erasure can be asserted on real content."""
    ids = {
        'agent': uuid4().hex,
        'conversation': uuid4().hex,
        'message': uuid4().hex,
        'memory': uuid4().hex,
    }
    async with database.sessions.begin() as db:
        db.add(Agent(
            id=ids['agent'], organization_id=organization_id,
            owner_id=BOOTSTRAP_ADMIN_USER_ID, agent_name='dsar-agent',
        ))
        await db.flush()
        db.add(Conversation(
            id=ids['conversation'], organization_id=organization_id,
            owner_id=BOOTSTRAP_ADMIN_USER_ID, agent_id=ids['agent'],
            title='dsar-title',
        ))
        await db.flush()
        db.add(Message(
            id=ids['message'], organization_id=organization_id,
            conversation_id=ids['conversation'], user_id=BOOTSTRAP_ADMIN_USER_ID,
            role='user', message='hello-dsar',
        ))
        db.add(Memory(
            id=ids['memory'], organization_id=organization_id,
            owner_id=BOOTSTRAP_ADMIN_USER_ID, content='remember-this',
        ))
    return ids


# The LangGraph saver tables are created by the production migration, not by ORM metadata,
# and are addressed by thread id only. Mirror the minimal production shape here so the
# erase path's raw-SQL cleanup can be exercised against a real table.
_SAVER_TABLE_DDL = (
    'CREATE TABLE IF NOT EXISTS checkpoints (thread_id TEXT NOT NULL, '
    'checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL, '
    'PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id))',
    'CREATE TABLE IF NOT EXISTS checkpoint_blobs (thread_id TEXT NOT NULL, '
    'checkpoint_ns TEXT NOT NULL, channel TEXT NOT NULL, version TEXT NOT NULL, '
    'PRIMARY KEY (thread_id, checkpoint_ns, channel, version))',
    'CREATE TABLE IF NOT EXISTS checkpoint_writes (thread_id TEXT NOT NULL, '
    'checkpoint_ns TEXT NOT NULL, checkpoint_id TEXT NOT NULL, task_id TEXT NOT NULL, '
    'idx INTEGER NOT NULL, '
    'PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx))',
)
_SAVER_TABLES = ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')
_SAVER_COUNT_SQL = {
    table: text(f'SELECT COUNT(*) FROM {table} WHERE thread_id = :thread')
    for table in _SAVER_TABLES
}


async def _seed_saver_rows(database, threads: list[str]) -> None:
    async with database.engine.begin() as connection:
        for ddl in _SAVER_TABLE_DDL:
            await connection.execute(text(ddl))
        for thread in threads:
            await connection.execute(text(
                "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id) "
                "VALUES (:thread, '', :checkpoint)",
            ), {'thread': thread, 'checkpoint': f'ckpt-{thread}'})
            await connection.execute(text(
                "INSERT INTO checkpoint_blobs (thread_id, checkpoint_ns, channel, version) "
                "VALUES (:thread, '', 'messages', '1')",
            ), {'thread': thread})
            await connection.execute(text(
                'INSERT INTO checkpoint_writes '
                '(thread_id, checkpoint_ns, checkpoint_id, task_id, idx) '
                "VALUES (:thread, '', :checkpoint, 'task', 0)",
            ), {'thread': thread, 'checkpoint': f'ckpt-{thread}'})


async def _saver_row_count(database, table: str, thread_id: str) -> int:
    async with database.engine.connect() as connection:
        return int(await connection.scalar(
            _SAVER_COUNT_SQL[table], {'thread': thread_id},
        ) or 0)


async def _create_org(
    database, account_id: str, slug: str = 'acme', username: str = 'admin',
) -> str:
    organization_id = uuid4().hex
    async with database.sessions.begin() as db:
        db.add(Organization(
            id=organization_id, name=slug.title(), slug=slug,
            owner_account_id=account_id,
        ))
        await db.flush()
        user = User(
            id=uuid4().hex, organization_id=organization_id, username=username,
            email=None, status=1, account_id=account_id, real_name=f'{slug} owner',
        )
        db.add(user)
        await db.flush()
        db.add(UserOrganization(
            account_id=account_id, organization_id=organization_id, user_id=user.id,
            status='ACTIVE', is_default=False,
        ))
    return organization_id


async def _organization(database, organization_id: str):
    async with database.sessions() as db:
        return await db.get(Organization, organization_id)


async def _deletion(database, organization_id: str):
    with tenant_bypass('test: read the deletion ledger'):
        async with database.sessions() as db:
            return await db.scalar(
                select(TenantDeletion)
                .where(TenantDeletion.organization_id == organization_id)
                .order_by(TenantDeletion.requested_at.desc()),
            )


async def _steps(database, deletion_id: str) -> dict[str, TenantDeletionStep]:
    with tenant_bypass('test: read the deletion step ledger'):
        async with database.sessions() as db:
            rows = list(await db.scalars(
                select(TenantDeletionStep)
                .where(TenantDeletionStep.deletion_id == deletion_id),
            ))
    return {row.step_key: row for row in rows}


async def _events(database, organization_id: str) -> list[TenantLifecycleEvent]:
    with tenant_bypass('test: read the lifecycle audit ledger'):
        async with database.sessions() as db:
            return list(await db.scalars(select(TenantLifecycleEvent).where(
                TenantLifecycleEvent.organization_id == organization_id,
            )))


async def _jobs(database, organization_id: str, kind: str) -> list[Job]:
    async with database.sessions() as db:
        return list(await db.scalars(select(Job).where(
            Job.organization_id == organization_id, Job.kind == kind,
        )))


async def _purge(settings, database, organization_id: str, deletion_id: str):
    handler = PurgeJobHandler(settings, database)
    context = JobContext(
        job_id=f'job-{deletion_id}',
        organization_id=organization_id,
        kind=PURGE_JOB_KIND,
        payload={'deletionId': deletion_id, 'organizationId': organization_id},
        attempt=1,
        worker_id='test-worker',
        attempt_token='test-token',
        deadline=now_ms() + 600_000,
    )
    return await handler(context, database)


# --------------------------------------------------------------- deactivate/reactivate


async def test_deactivate_gates_sessions_and_fails_queued_jobs(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    async with database.sessions.begin() as db:
        db.add(Job(organization_id=organization_id, kind='index.document', status='queued'))

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/deactivate',
        headers={**headers, 'Idempotency-Key': 'deact-1'},
    )
    assert response.status_code == 200, response.text
    assert response.json()['data']['lifecycleState'] == LIFECYCLE_DEACTIVATED
    assert response.json()['data']['deactivatedAt']

    organization = await _organization(database, organization_id)
    assert organization.lifecycle_state == LIFECYCLE_DEACTIVATED
    assert organization.status == 'ACTIVE'  # billing status is untouched

    async with database.sessions() as db:
        live = await db.scalar(select(func.count()).select_from(Session).where(
            Session.organization_id == organization_id,
            Session.revoked_at.is_(None),
        ))
    assert live == 0
    jobs = await _jobs(database, organization_id, 'index.document')
    assert jobs and all(job.status == 'failed' for job in jobs)
    assert all(job.error == 'ORGANIZATION_INACTIVE' for job in jobs)

    # The pre-deactivation token is invalid immediately (session revoked).
    assert (await client.get('/api/v1/auth/me', headers=headers)).status_code == 401
    # Health is not gated.
    assert (await client.get('/health/live')).status_code == 200

    # Login is allowlisted, so an owner can get back in; a valid session still hits the
    # lifecycle gate on every product endpoint with the documented 403 envelope.
    fresh_headers, _ = await _login(client, password, slug='acme')
    gated = await client.get('/api/v1/auth/me', headers=fresh_headers)
    assert gated.status_code == 403, gated.text
    assert gated.json()['code'] == 'ORGANIZATION_INACTIVE'
    assert gated.json()['requestId']

    # Repeating deactivate is idempotent: no second lifecycle event, still 200.
    again = await client.post(
        f'/api/v1/organizations/{organization_id}/deactivate',
        headers={**fresh_headers, 'Idempotency-Key': 'deact-1'},
    )
    assert again.status_code == 200, again.text

    reactivated = await client.post(
        f'/api/v1/organizations/{organization_id}/reactivate', headers=fresh_headers,
    )
    assert reactivated.status_code == 200, reactivated.text
    assert reactivated.json()['data']['lifecycleState'] == LIFECYCLE_ACTIVE
    assert reactivated.json()['data']['deactivatedAt'] is None
    # The fresh session was never revoked and product access resumes.
    assert (await client.get('/api/v1/auth/me', headers=fresh_headers)).status_code == 200

    events = await _events(database, organization_id)
    actions = [event.action for event in events]
    assert actions.count('ORGANIZATION_DEACTIVATED') == 1
    assert actions.count('ORGANIZATION_REACTIVATED') == 1


async def test_reactivate_requires_deactivated_state(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/reactivate', headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()['data']['lifecycleState'] == LIFECYCLE_ACTIVE
    assert await _events(database, organization_id) == []


# --------------------------------------------------------------------- soft delete/cancel


async def test_soft_delete_schedules_purge_and_can_be_cancelled(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**headers, 'Idempotency-Key': 'delete-1'},
        json={'mode': 'SOFT_DELETE', 'confirm': 'acme'},
    )
    assert response.status_code == 200, response.text
    deletion = response.json()['data']
    assert deletion['status'] == DELETION_SCHEDULED
    now = now_ms()
    assert now + 29 * DAY <= deletion['scheduledFor'] <= now + 31 * DAY

    organization = await _organization(database, organization_id)
    assert organization.lifecycle_state == LIFECYCLE_PENDING_DELETION
    assert organization.deleted_at is not None

    # One purge job, scheduled for the end of the grace window.
    jobs = await _jobs(database, organization_id, PURGE_JOB_KIND)
    assert len(jobs) == 1
    assert jobs[0].status == 'queued'
    assert jobs[0].available_at == deletion['scheduledFor']
    assert json.loads(jobs[0].payload) == {
        'deletionId': deletion['deletionId'], 'organizationId': organization_id,
    }

    # The gate is immediately active for a still-authenticated fresh session. The delete
    # revoked every pre-existing session, so a retry (replay) must re-authenticate first.
    fresh_headers, _ = await _login(client, password, slug='acme')
    replay = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**fresh_headers, 'Idempotency-Key': 'delete-1'},
        json={'mode': 'SOFT_DELETE', 'confirm': 'acme'},
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()['data']['deletionId'] == deletion['deletionId']
    assert len(await _jobs(database, organization_id, PURGE_JOB_KIND)) == 1
    with tenant_bypass('test: count deletion ledger rows'):
        async with database.sessions() as db:
            total = await db.scalar(select(func.count()).select_from(TenantDeletion).where(
                TenantDeletion.organization_id == organization_id,
            ))
    assert total == 1

    blocked = await client.get('/api/v1/auth/me', headers=fresh_headers)
    assert blocked.status_code == 403
    assert blocked.json()['code'] == 'ORGANIZATION_INACTIVE'

    cancelled = await client.post(
        f'/api/v1/organizations/{organization_id}/delete/cancel', headers=fresh_headers,
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()['data']['deletion']['status'] == DELETION_CANCELED
    organization = await _organization(database, organization_id)
    assert organization.lifecycle_state == LIFECYCLE_ACTIVE
    assert organization.deleted_at is None

    jobs = await _jobs(database, organization_id, PURGE_JOB_KIND)
    assert jobs[0].status == 'failed'
    assert jobs[0].error == 'DELETION_CANCELED'

    # Cancelling restores normal access for the surviving session.
    assert (await client.get('/api/v1/auth/me', headers=fresh_headers)).status_code == 200

    actions = [event.action for event in await _events(database, organization_id)]
    assert actions.count('ORGANIZATION_DELETION_REQUESTED') == 1
    assert actions.count('ORGANIZATION_DELETION_CANCELED') == 1


async def test_delete_requires_exact_slug_confirmation(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers=headers,
        json={'mode': 'HARD_DELETE', 'confirm': 'not-acme'},
    )
    assert response.status_code == 400, response.text
    assert await _deletion(database, organization_id) is None


# --------------------------------------------------------------------------- purge


async def _tenant_row_counts(database, organization_id: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    with tenant_bypass('test: count every tenant table'):
        async with database.sessions() as db:
            for table in Base.metadata.sorted_tables:
                if 'organization_id' not in table.c or table.name in KEEP_TABLES:
                    continue
                counts[table.name] = int(await db.scalar(
                    select(func.count()).select_from(table).where(
                        table.c.organization_id == organization_id,
                    ),
                ) or 0)
    return counts


async def test_erasure_purges_every_tenant_table_and_keeps_the_ledger(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    async with database.sessions.begin() as db:
        db.add(CheckpointThread(
            organization_id=organization_id, thread_id=uuid4().hex,
            run_id=None, scope='WORKFLOW', created_at=now_ms(),
        ))

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**headers, 'Idempotency-Key': 'erase-1'},
        json={'mode': 'ERASURE', 'confirm': 'acme', 'reason': 'subject request'},
    )
    assert response.status_code == 200, response.text
    deletion = await _deletion(database, organization_id)
    assert deletion is not None and deletion.status == DELETION_SCHEDULED
    assert deletion.mode == 'ERASURE'
    assert deletion.scheduled_for <= now_ms()

    result = await _purge(settings, database, organization_id, deletion.id)
    assert result.status == 'succeeded'

    # Organization row physically gone, every tenant table empty.
    assert await _organization(database, organization_id) is None
    counts = await _tenant_row_counts(database, organization_id)
    assert counts, 'expected tenant-scoped tables'
    assert all(count == 0 for count in counts.values()), {
        name: count for name, count in counts.items() if count
    }

    # The purge job itself cascaded with the organization.
    assert await _jobs(database, organization_id, PURGE_JOB_KIND) == []

    # Ledger and audit survive (no FK) and remain readable under bypass.
    deletion = await _deletion(database, organization_id)
    assert deletion.status == DELETION_COMPLETED
    assert deletion.completed_at is not None
    steps = await _steps(database, deletion.id)
    assert list(steps) == list(STEP_ORDER)
    assert all(step.status == 'DONE' for step in steps.values())
    assert all(step.attempt == 1 for step in steps.values())
    assert all(step.detail_json for step in steps.values())

    events = await _events(database, organization_id)
    actions = [event.action for event in events]
    assert actions.count('ORGANIZATION_DELETION_REQUESTED') == 1
    assert actions.count('ORGANIZATION_ERASED') == 1
    assert actions.count('ORGANIZATION_PURGE_STEP') == len(STEP_ORDER)
    erased = next(event for event in events if event.action == 'ORGANIZATION_ERASED')
    assert json.loads(erased.detail_json) == {'erasure': True}

    # Running the same job again is a no-op: the completed ledger is terminal.
    before = len(await _events(database, organization_id))
    replay = await _purge(settings, database, organization_id, deletion.id)
    assert replay.status == 'succeeded'
    assert len(await _events(database, organization_id)) == before


async def test_purge_steps_are_idempotent(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**headers, 'Idempotency-Key': 'idem-steps'},
        json={'mode': 'HARD_DELETE', 'confirm': 'acme'},
    )
    assert response.status_code == 200, response.text
    deletion = await _deletion(database, organization_id)

    # The delete revoked the original session; open a live one so the step has work to do.
    await _login(client, password, slug='acme')
    with tenant_bypass('test: run a step twice'):
        async with database.sessions.begin() as db:
            context = PurgeContext(
                settings=settings, organization_id=organization_id, deletion=deletion,
            )
            first = await STEP_FUNCTIONS['revoke_and_cancel'](db, context)
            second = await STEP_FUNCTIONS['revoke_and_cancel'](db, context)
    assert first['sessionsRevoked'] >= 1
    assert second['sessionsRevoked'] == 0
    assert second['jobsCanceled'] == 0
    # The deletion can then run to completion from that already-advanced state.
    result = await _purge(settings, database, organization_id, deletion.id)
    assert result.status == 'succeeded'
    assert await _organization(database, organization_id) is None


async def test_failed_deletion_can_resume_from_failed_step(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    organization_id = await _create_org(database, account_id)
    await _switch(client, headers, 'acme', organization_id)

    response = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**headers, 'Idempotency-Key': 'resume-1'},
        json={'mode': 'HARD_DELETE', 'confirm': 'acme'},
    )
    assert response.status_code == 200, response.text
    deletion = await _deletion(database, organization_id)

    # Simulate a terminal failure at one step and a completed earlier step.
    with tenant_bypass('test: inject a failed step'):
        async with database.sessions.begin() as db:
            deletion_row = await db.get(TenantDeletion, deletion.id)
            deletion_row.status = DELETION_FAILED
            deletion_row.last_error = 'S3Unavailable: simulated'
            done = await db.scalar(select(TenantDeletionStep).where(
                TenantDeletionStep.deletion_id == deletion.id,
                TenantDeletionStep.step_key == 'revoke_and_cancel',
            ))
            done.status = 'DONE'
            done.attempt = 1
            failed = await db.scalar(select(TenantDeletionStep).where(
                TenantDeletionStep.deletion_id == deletion.id,
                TenantDeletionStep.step_key == 'object_storage',
            ))
            failed.status = 'FAILED'
            failed.attempt = 2
            failed.last_error = 'S3Unavailable: simulated'

    # Operator retries through the documented path: same Idempotency-Key reopens the
    # failed steps and queues one new purge job without creating a second deletion.
    fresh_headers, _ = await _login(client, password, slug='acme')
    retried = await client.post(
        f'/api/v1/organizations/{organization_id}/delete',
        headers={**fresh_headers, 'Idempotency-Key': 'resume-1'},
        json={'mode': 'HARD_DELETE', 'confirm': 'acme'},
    )
    assert retried.status_code == 200, retried.json()
    assert retried.json()['data']['deletionId'] == deletion.id
    assert retried.json()['data']['status'] == DELETION_SCHEDULED

    steps = await _steps(database, deletion.id)
    assert steps['revoke_and_cancel'].status == 'DONE'  # completed work is not redone
    assert steps['object_storage'].status == 'PENDING'
    assert steps['object_storage'].attempt == 0
    assert all(steps[key].status == 'PENDING' for key in STEP_ORDER[2:])
    assert len(await _jobs(database, organization_id, PURGE_JOB_KIND)) == 2

    result = await _purge(settings, database, organization_id, deletion.id)
    assert result.status == 'succeeded'
    assert await _organization(database, organization_id) is None
    deletion = await _deletion(database, organization_id)
    assert deletion.status == DELETION_COMPLETED


async def test_expired_storage_backend_fails_closed(tmp_path):
    """An S3-only object row on a LOCAL deployment must fail the step, not orphan data."""
    from app.files.entities import StoredFile

    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "storage.db"}',
    )
    from app.db import Database

    database = Database(settings)
    try:
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            db.add(Organization(id='org_s3', name='S3', slug='s3'))
            db.add(Account(id='acc_s3', email='s3@example.test', password_hash='x'))
            await db.flush()
            db.add(User(
                id='user_s3', organization_id='org_s3', username='s3',
                account_id='acc_s3', status=1,
            ))
            await db.flush()
            db.add(StoredFile(
                organization_id='org_s3', owner_id='user_s3', purpose='upload',
                object_key='tenant/file.bin', original_filename='file.bin',
                media_type='application/octet-stream', size=1, sha256='0' * 64,
                platform='S3',
            ))
        async with database.sessions.begin() as db:
            deletion = TenantDeletion(
                organization_id='org_s3', idempotency_key='storage-1',
                status=DELETION_SCHEDULED, mode='HARD_DELETE',
                requested_at=now_ms(), scheduled_for=now_ms(),
            )
            db.add(deletion)
            await db.flush()
            context = PurgeContext(
                settings=settings, organization_id='org_s3', deletion=deletion,
            )
            with tenant_bypass('test: missing storage backend'):
                with pytest.raises(PlatformError) as missing:
                    await STEP_FUNCTIONS['object_storage'](db, context)
        assert missing.value.code == 'FILE_STORAGE_NOT_CONFIGURED'
        assert missing.value.http_status == 503
    finally:
        await database.close()


# --------------------------------------------------------------------------- export


async def test_organization_export_is_scoped_redacted_and_stable(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, data = await _login(client, password)
    organization_id = data['tenantId']
    account_id = await _admin_account_id(database)
    other_organization = await _create_org(
        database, account_id, slug='acme', username='beta',
    )

    response = await client.get(
        f'/api/v1/organizations/{organization_id}/export', headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.headers['content-type'].startswith('application/x-ndjson')

    documents = [json.loads(line) for line in response.text.splitlines()]
    assert documents[0]['type'] == 'manifest'
    assert documents[0]['organizationId'] == organization_id
    assert documents[0]['schemaVersion'] == 2
    assert documents[0]['alembicRevision'] == ALEMBIC_REVISION
    assert documents[0]['redactedColumns']

    rows = [document for document in documents[1:] if document['type'] == 'table']
    assert rows
    for document in rows:
        row = document['row']
        if document['table'] == 'organizations':
            assert row['id'] == organization_id
        elif 'organization_id' in row:
            assert row['organization_id'] == organization_id

    # Secret columns never leave the server; the raw session token is absent.
    session_rows = [row for row in rows if row['table'] == 'sessions']
    assert session_rows
    assert all(row['row']['token_hash'] == EXPORT_SECRET for row in session_rows)
    assert data['tokenValue'] not in response.text
    # No row, id or PII of the other organization leaks into the bundle.
    assert other_organization not in response.text
    assert '"beta"' not in response.text

    # The export is audited with table names and counts only, never content.
    exported = [event for event in await _events(database, organization_id)
                if event.action == 'ORGANIZATION_EXPORTED']
    assert len(exported) == 1
    detail = json.loads(exported[0].detail_json)
    assert detail['tables'] and all('name' in item and 'count' in item for item in detail['tables'])
    assert 'sessions' in {item['name'] for item in detail['tables']}

    # Two direct streams of unchanged data are identical apart from the manifest clock.
    async def _lines():
        return [json.loads(line) async for line in export_stream(
            settings, database, organization_id,
        )]

    first = await _lines()
    second = await _lines()
    first[0].pop('generatedAt')
    second[0].pop('generatedAt')
    assert first == second


async def test_account_export_streams_own_content_redacted(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    account_id = await _admin_account_id(database)
    await _seed_account_content(database, data['tenantId'])

    response = await client.get('/api/v1/account/export', headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'].startswith('application/x-ndjson')

    documents = [json.loads(line) for line in response.text.splitlines()]
    manifest = documents[0]
    assert manifest['type'] == 'manifest'
    assert manifest['scope'] == 'account'
    assert manifest['accountId'] == account_id
    assert manifest['schemaVersion'] == 2
    assert manifest['alembicRevision'] == ALEMBIC_REVISION
    assert {'aigc_conversation', 'aigc_message', 'sessions'} <= {
        item['name'] for item in manifest['tables']
    }

    rows = [document for document in documents[1:] if document['type'] == 'table']
    by_table: dict[str, list[dict]] = {}
    for document in rows:
        by_table.setdefault(document['table'], []).append(document['row'])
    # Own content is present: a DSAR bundle is useless if it omits messages.
    assert [row['message'] for row in by_table['aigc_message']] == ['hello-dsar']
    assert by_table['aigc_conversation'][0]['title'] == 'dsar-title'
    assert by_table['accounts'][0]['email'] == 'admin@langchat.local'
    # Secret columns are always redacted, including the live session token hash.
    assert all(row['password_hash'] == EXPORT_SECRET for row in by_table['accounts'])
    assert all(row['token_hash'] == EXPORT_SECRET for row in by_table['sessions'])
    assert data['tokenValue'] not in response.text


async def test_tenant_export_reports_truncation_instead_of_silent_drop(lifecycle_app):
    _client, database, settings, _password = lifecycle_app
    organization_id = settings.default_organization_id
    # The default cap is 1000 rows per table; 1005 events must not disappear silently.
    async with database.sessions.begin() as db:
        for index in range(1005):
            db.add(TenantLifecycleEvent(
                organization_id=organization_id,
                action='TEST_BULK',
                detail_json=json.dumps({'index': index}),
            ))

    documents = [json.loads(line) async for line in export_stream(
        settings, database, organization_id,
    )]
    manifest = documents[0]
    assert manifest['schemaVersion'] == 2
    assert manifest['maxRows'] == settings.tenant_export_max_rows
    assert manifest['truncated'] is True
    assert 'aigc_tenant_lifecycle_event' in manifest['truncatedTables']
    entry = next(
        item for item in manifest['tables']
        if item['name'] == 'aigc_tenant_lifecycle_event'
    )
    assert entry['count'] >= 1005
    assert entry['exported'] == settings.tenant_export_max_rows
    assert any(
        'aigc_tenant_lifecycle_event' in warning and 'only' in warning
        for warning in manifest['warnings']
    )
    emitted = [
        document for document in documents[1:]
        if document['table'] == 'aigc_tenant_lifecycle_event'
    ]
    assert len(emitted) == settings.tenant_export_max_rows
    assert len(emitted) < entry['count']


# --------------------------------------------------------------------- account erasure


async def test_account_erase_anonymises_and_erases_content(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    account_id = await _admin_account_id(database)
    await _seed_account_content(database, data['tenantId'])

    response = await client.post('/api/v1/account/erase', headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()['data'] == {'accountId': account_id, 'erased': True}

    with tenant_bypass('test: verify account erasure'):
        async with database.sessions() as db:
            account = await db.get(Account, account_id)
            user = await db.get(User, BOOTSTRAP_ADMIN_USER_ID)
            live_sessions = await db.scalar(select(func.count()).select_from(Session).where(
                Session.account_id == account_id, Session.revoked_at.is_(None),
            ))
            conversations = await db.scalar(select(func.count()).select_from(
                Conversation,
            ).where(Conversation.owner_id == BOOTSTRAP_ADMIN_USER_ID))
            messages = await db.scalar(select(func.count()).select_from(Message).where(
                Message.user_id == BOOTSTRAP_ADMIN_USER_ID,
            ))
            memories = await db.scalar(select(func.count()).select_from(Memory).where(
                Memory.owner_id == BOOTSTRAP_ADMIN_USER_ID,
            ))
            agents = await db.scalar(select(func.count()).select_from(Agent).where(
                Agent.owner_id == BOOTSTRAP_ADMIN_USER_ID,
            ))
    # All subject content, including the agent they owned, is physically gone.
    assert (conversations, messages, memories, agents) == (0, 0, 0, 0)
    assert account.email == f'deleted+{account_id}@invalid'
    assert account.password_hash == '!'
    assert account.email_verified_at is None
    assert account.last_login_at is None
    assert account.status == 0
    assert user.username == f'deleted-{BOOTSTRAP_ADMIN_USER_ID}'
    assert user.real_name is None and user.phone is None and user.email is None
    assert live_sessions == 0

    # The old token no longer authenticates and the old handle no longer signs in.
    assert (await client.get('/api/v1/auth/me', headers=headers)).status_code == 401
    old_login = await client.post('/api/v1/auth/login', json={
        'username': 'admin', 'password': password,
    })
    assert old_login.status_code == 401

    events = await _events(database, data['tenantId'])
    assert [event.action for event in events].count('ACCOUNT_ERASED') == 1
    erased = next(event for event in events if event.action == 'ACCOUNT_ERASED')
    assert json.loads(erased.detail_json) == {'accountId': account_id}


async def test_account_erase_removes_langgraph_saver_state(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    organization_id = data['tenantId']
    run_id = uuid4().hex
    subject_thread = f'thread-{uuid4().hex}'
    other_thread = f'thread-{uuid4().hex}'
    checkpoint_id = f'ckpt-{uuid4().hex}'

    async with database.sessions.begin() as db:
        db.add(Run(
            id=run_id, organization_id=organization_id,
            principal_id=BOOTSTRAP_ADMIN_USER_ID, status='SUCCEEDED',
            checkpoint_thread_id=subject_thread,
        ))
        await db.flush()
        db.add(CheckpointThread(
            organization_id=organization_id, thread_id=subject_thread,
            run_id=run_id, scope='run',
        ))
        db.add(RunCheckpointRef(
            organization_id=organization_id, run_id=run_id,
            checkpoint_id=checkpoint_id, namespace='', schema_version=1,
        ))
    await _seed_saver_rows(database, [subject_thread, other_thread])

    response = await client.post('/api/v1/account/erase', headers=headers)
    assert response.status_code == 200, response.text

    # The saver blobs and the thread mapping are gone; another thread's state survives.
    for table in _SAVER_TABLES:
        assert await _saver_row_count(database, table, subject_thread) == 0
        assert await _saver_row_count(database, table, other_thread) == 1

    with tenant_bypass('test: verify saver erasure'):
        async with database.sessions() as db:
            assert await db.get(Run, run_id) is None
            assert await db.scalar(select(func.count()).select_from(
                CheckpointThread,
            ).where(CheckpointThread.thread_id == subject_thread)) == 0
            assert await db.scalar(select(func.count()).select_from(
                RunCheckpointRef,
            ).where(RunCheckpointRef.run_id == run_id)) == 0


async def test_account_export_covers_every_table_erasure_deletes(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    account_id = await _admin_account_id(database)
    await _seed_account_content(database, data['tenantId'])
    # A run with a thread mapping makes the erase path emit the checkpoint-mapping
    # deletes too, so parity covers ``aigc_checkpoint_thread``/``aigc_run_checkpoint_ref``.
    run_id = uuid4().hex
    thread_id = f'thread-{uuid4().hex}'
    async with database.sessions.begin() as db:
        db.add(Run(
            id=run_id, organization_id=data['tenantId'],
            principal_id=BOOTSTRAP_ADMIN_USER_ID, status='SUCCEEDED',
            checkpoint_thread_id=thread_id,
        ))
        await db.flush()
        db.add(CheckpointThread(
            organization_id=data['tenantId'], thread_id=thread_id,
            run_id=run_id, scope='run',
        ))
        db.add(RunCheckpointRef(
            organization_id=data['tenantId'], run_id=run_id,
            checkpoint_id=f'ckpt-{uuid4().hex}', namespace='', schema_version=1,
        ))

    # The bundle is computed before erasure: memberships are deleted by the erase, so a
    # parity check that recomputed them afterwards could never describe what was erased.
    with tenant_bypass('test: compute account export coverage'):
        async with database.sessions() as db:
            exported = await account_export_table_names(db, account_id)

    # Capture the ORM DELETE targets the erase path actually executes. Raw saver deletes
    # are excluded because those tables are not ORM metadata and hold no exportable rows.
    deleted: set[str] = set()

    def capture(_conn, clauseelement, _multiparams, _params, _execution_options):
        table = getattr(clauseelement, 'table', None)
        if isinstance(clauseelement, Delete) and table is not None:
            deleted.add(table.name)

    event.listen(database.engine.sync_engine, 'before_execute', capture)
    try:
        response = await client.post('/api/v1/account/erase', headers=headers)
    finally:
        event.remove(database.engine.sync_engine, 'before_execute', capture)
    assert response.status_code == 200, response.text

    # Sanity: the erase really did delete subject-owned tables, not just account rows.
    assert {
        'aigc_agent', 'aigc_knowledge', 'aigc_docs', 'aigc_prompt_template',
        'aigc_workflow', 'aigc_skill', 'aigc_datasource', 'aigc_query_review',
        'aigc_openapi_connector', 'aigc_notification', 'aigc_content_check',
        'aigc_checkpoint_thread', 'aigc_run_checkpoint_ref',
        'organization_invitations',
    } <= deleted
    missing = deleted - exported
    assert not missing, (
        'erase deletes tables the account export never selects: '
        f'{sorted(missing)}'
    )


async def test_account_erase_requires_ownership_transfer(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, _data = await _login(client, password)
    account_id = await _admin_account_id(database)
    # Give the account an organization it owns with a second member.
    organization_id = await _create_org(database, account_id, slug='owned')
    async with database.sessions.begin() as db:
        db.add(Account(id='acc_other', email='other@example.test', password_hash='x'))
        await db.flush()
        db.add(User(
            id='user_other', organization_id=organization_id, username='other',
            account_id='acc_other', status=1,
        ))
        await db.flush()
        db.add(UserOrganization(
            account_id='acc_other', organization_id=organization_id,
            user_id='user_other', status='ACTIVE', is_default=False,
        ))

    response = await client.post('/api/v1/account/erase', headers=headers)
    assert response.status_code == 409, response.text
    assert response.json()['code'] == 'OWNER_TRANSFER_REQUIRED'
    async with database.sessions() as db:
        assert (await db.get(Account, account_id)).status == 1


# ------------------------------------------------------------------ DSAR ticket flow


async def test_account_export_request_token_is_one_time_and_expires(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    await _seed_account_content(database, data['tenantId'])

    submitted = await client.post(
        '/api/v1/account/requests', headers=headers, json={'type': 'export'},
    )
    assert submitted.status_code == 200, submitted.text
    ticket = submitted.json()['data']
    assert ticket['status'] == 'pending'
    assert ticket['downloadAvailable'] is False
    request_id = ticket['requestId']

    status = await client.get(f'/api/v1/account/requests/{request_id}', headers=headers)
    assert status.status_code == 200
    assert status.json()['data']['status'] == 'pending'

    processed = await client.post(
        f'/api/v1/account/requests/{request_id}/process', headers=headers,
    )
    assert processed.status_code == 200, processed.text
    body = processed.json()['data']
    assert body['status'] == 'completed'
    assert body['downloadAvailable'] is True
    raw_token = body['downloadToken']

    # Only the SHA-256 hash is persisted, never the bearer value.
    with tenant_bypass('test: inspect DSAR ticket'):
        async with database.sessions() as db:
            stored = await db.get(DataSubjectRequest, request_id)
            stored_hash = stored.download_token
            stored_expiry = stored.expires_at
    assert stored_hash is not None and stored_hash != raw_token
    assert len(stored_hash) == 64 and all(c in '0123456789abcdef' for c in stored_hash)
    assert stored_expiry and stored_expiry > now_ms()

    rejected = await client.get(
        f'/api/v1/account/requests/{request_id}/download',
        headers=headers, params={'token': 'not-the-token'},
    )
    assert rejected.status_code == 403
    assert rejected.json()['code'] == 'DSAR_TOKEN_INVALID'

    downloaded = await client.get(
        f'/api/v1/account/requests/{request_id}/download',
        headers=headers, params={'token': raw_token},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers['content-type'].startswith('application/x-ndjson')
    documents = [json.loads(line) for line in downloaded.text.splitlines()]
    assert {document['type'] for document in documents} == {'manifest', 'table'}
    assert any(
        document.get('table') == 'aigc_message'
        and document['row']['message'] == 'hello-dsar'
        for document in documents
    )

    reused = await client.get(
        f'/api/v1/account/requests/{request_id}/download',
        headers=headers, params={'token': raw_token},
    )
    assert reused.status_code == 403
    assert reused.json()['code'] == 'DSAR_TOKEN_INVALID'

    # A second ticket whose expiry has passed is refused with a distinct code.
    second = await client.post(
        '/api/v1/account/requests', headers=headers, json={'type': 'export'},
    )
    second_id = second.json()['data']['requestId']
    issued = await client.post(
        f'/api/v1/account/requests/{second_id}/process', headers=headers,
    )
    second_token = issued.json()['data']['downloadToken']
    with tenant_bypass('test: expire DSAR ticket'):
        async with database.sessions.begin() as db:
            record = await db.get(DataSubjectRequest, second_id)
            record.expires_at = now_ms() - 1
    expired = await client.get(
        f'/api/v1/account/requests/{second_id}/download',
        headers=headers, params={'token': second_token},
    )
    assert expired.status_code == 410
    assert expired.json()['code'] == 'DSAR_TOKEN_EXPIRED'

    invalid_type = await client.post(
        '/api/v1/account/requests', headers=headers, json={'type': 'sell'},
    )
    assert invalid_type.status_code == 400

    actions = {event.action for event in await _events(database, data['tenantId'])}
    assert {'ACCOUNT_DSAR_REQUESTED', 'ACCOUNT_DSAR_COMPLETED',
            'ACCOUNT_DSAR_DOWNLOADED'} <= actions


async def test_dsar_erase_blocks_until_ownership_transfer_then_erases(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    account_id = await _admin_account_id(database)
    await _seed_account_content(database, data['tenantId'])
    # One organization the account owns with a second member, plus the default org.
    owned_org = await _create_org(database, account_id, slug='owned')
    async with database.sessions.begin() as db:
        db.add(Account(id='acc_other', email='other@example.test', password_hash='x'))
        await db.flush()
        db.add(User(
            id='user_other', organization_id=owned_org, username='other',
            account_id='acc_other', status=1,
        ))
        await db.flush()
        db.add(UserOrganization(
            account_id='acc_other', organization_id=owned_org,
            user_id='user_other', status='ACTIVE', is_default=False,
        ))
    owned_headers, _ = await _login(client, password, slug='owned')

    submitted = await client.post(
        '/api/v1/account/requests', headers=owned_headers, json={'type': 'erase'},
    )
    assert submitted.status_code == 200, submitted.text
    blocked_id = submitted.json()['data']['requestId']
    blocked = await client.post(
        f'/api/v1/account/requests/{blocked_id}/process', headers=owned_headers,
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()['code'] == 'OWNER_TRANSFER_REQUIRED'
    with tenant_bypass('test: rejected DSAR ticket'):
        async with database.sessions() as db:
            assert (await db.get(DataSubjectRequest, blocked_id)).status == 'rejected'

    transferred = await client.post(
        f'/api/v1/organizations/{owned_org}/transfer-ownership',
        headers=owned_headers,
        json={'targetAccountId': 'acc_other', 'reason': 'DSAR erasure'},
    )
    assert transferred.status_code == 200, transferred.text
    assert transferred.json()['data']['ownerAccountId'] == 'acc_other'
    organization = await _organization(database, owned_org)
    assert organization.owner_account_id == 'acc_other'

    submitted = await client.post(
        '/api/v1/account/requests', headers=owned_headers, json={'type': 'erase'},
    )
    erased = await client.post(
        f"/api/v1/account/requests/{submitted.json()['data']['requestId']}/process",
        headers=owned_headers,
    )
    assert erased.status_code == 200, erased.text
    assert erased.json()['data']['status'] == 'completed'

    with tenant_bypass('test: verify DSAR erasure'):
        async with database.sessions() as db:
            assert (await db.get(Account, account_id)).status == 0
            assert await db.scalar(select(func.count()).select_from(
                Conversation,
            ).where(Conversation.owner_id == BOOTSTRAP_ADMIN_USER_ID)) == 0
            assert await db.scalar(select(func.count()).select_from(
                UserOrganization,
            ).where(UserOrganization.account_id == account_id)) == 0

    actions = [event.action for event in await _events(database, owned_org)]
    assert actions.count('ORGANIZATION_OWNERSHIP_TRANSFERRED') == 1
    assert actions.count('ACCOUNT_ERASED') == 1


# ------------------------------------------------------------------ audit list API


async def test_audit_list_filters_paginates_and_requires_org_scope(lifecycle_app):
    client, database, _settings, password = lifecycle_app
    headers, data = await _login(client, password)
    organization_id = data['tenantId']
    account_id = await _admin_account_id(database)

    for _ in range(3):
        response = await client.get(
            f'/api/v1/organizations/{organization_id}/export', headers=headers,
        )
        assert response.status_code == 200
    await client.post(
        f'/api/v1/organizations/{organization_id}/deactivate',
        headers=headers, json={'reason': 'audit test'},
    )
    # Deactivation revokes every session, including this one.
    headers, _ = await _login(client, password)
    await client.post(
        f'/api/v1/organizations/{organization_id}/reactivate', headers=headers,
    )

    page_one = await client.get(
        f'/api/v1/organizations/{organization_id}/audit-events',
        headers=headers, params={'page': 1, 'pageSize': 2},
    )
    assert page_one.status_code == 200, page_one.text
    body = page_one.json()['data']
    assert body['page'] == 1 and body['pageSize'] == 2
    assert len(body['items']) == 2
    assert body['total'] >= 5  # sign-in events plus the exports and deactivation
    assert all(item['organizationId'] == organization_id for item in body['items'])

    page_two = await client.get(
        f'/api/v1/organizations/{organization_id}/audit-events',
        headers=headers, params={'page': 2, 'pageSize': 2},
    )
    assert page_two.status_code == 200
    page_two_items = page_two.json()['data']['items']
    assert len(page_two_items) == 2
    assert {item['eventId'] for item in page_one.json()['data']['items']}.isdisjoint(
        {item['eventId'] for item in page_two_items},
    )

    filtered = await client.get(
        f'/api/v1/organizations/{organization_id}/audit-events',
        headers=headers, params={'action': 'ORGANIZATION_EXPORTED', 'pageSize': 50},
    )
    assert filtered.status_code == 200
    exports = filtered.json()['data']['items']
    assert exports and all(item['action'] == 'ORGANIZATION_EXPORTED' for item in exports)
    assert len(exports) == 3

    cutoff = exports[0]['createTime']
    windowed = await client.get(
        f'/api/v1/organizations/{organization_id}/audit-events',
        headers=headers, params={'from': cutoff, 'to': cutoff + 1},
    )
    assert windowed.status_code == 200
    assert {item['eventId'] for item in windowed.json()['data']['items']} == {
        exports[0]['eventId'],
    }

    # A session scoped to another organization cannot read this ledger.
    async with database.sessions.begin() as db:
        db.add(Organization(
            id='org_elsewhere', name='Elsewhere', slug='elsewhere',
            owner_account_id=account_id,
        ))
        await db.flush()
        other_user = User(
            id=uuid4().hex, organization_id='org_elsewhere', username='admin',
            account_id=account_id, status=1,
        )
        db.add(other_user)
        await db.flush()
        db.add(UserOrganization(
            account_id=account_id, organization_id='org_elsewhere',
            user_id=other_user.id, status='ACTIVE', is_default=False,
        ))
    elsewhere_headers, _ = await _login(client, password, slug='elsewhere')
    denied = await client.get(
        f'/api/v1/organizations/{organization_id}/audit-events',
        headers=elsewhere_headers,
    )
    assert denied.status_code == 403
    assert denied.json()['code'] == 'COMMON_403'


# ------------------------------------------------------- Wave 4 SUSPENDED regression


async def test_suspended_organization_reads_billing_but_spend_stays_402(lifecycle_app):
    client, database, settings, password = lifecycle_app
    headers, _data = await _login(client, password)

    subscription = await client.get('/api/v1/billing/subscription', headers=headers)
    assert subscription.status_code == 200, subscription.text
    assert subscription.json()['data']['status'] == 'SUSPENDED'
    assert subscription.json()['data']['plan']['code'] == 'PRO'

    usage = await client.get('/api/v1/billing/usage', headers=headers)
    assert usage.status_code == 200, usage.text
    metrics = {item['metric'] for item in usage.json()['data']['items']}
    assert 'run' in metrics

    # The spend gate is Wave 4's 402, not the lifecycle 403.
    async with database.sessions() as db:
        with pytest.raises(PlatformError) as blocked:
            await entitlements.status_gate(db, settings.default_organization_id)
    assert blocked.value.code == 'SUBSCRIPTION_INACTIVE'
    assert blocked.value.http_status == 402

    # The webhook path is authentication-free and never lifecycle-gated: a missing
    # signature yields the provider's 401, not ORGANIZATION_INACTIVE.
    webhook = await client.post('/api/v1/billing/webhook', content=b'{}')
    assert webhook.status_code == 401, webhook.text
    assert webhook.json()['code'] != 'ORGANIZATION_INACTIVE'