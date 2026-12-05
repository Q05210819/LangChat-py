"""Wave 1-E: cross-tenant paths fail closed.

Each case plants a row in another organization and checks that a caller (or a job)
in ``org_default`` cannot read, change or run it.
"""

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import app.main  # noqa: F401  loads every ORM module so Base.metadata is complete
from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.departments import DataScopeInput, set_role_data_scopes
from app.auth.entities import (
    DataScopeGrant,
    Department,
    Organization,
    Role,
    User,
    UserDepartment,
    now_ms,
)
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.db import Base, Database
from app.governance.alerts import COST_ALERT_JOB_KIND, CostAlertEvaluateJobHandler
from app.governance.cleanup import RETENTION_JOB_KIND, RetentionCleanupJobHandler
from app.governance.entities import SecurityEvent
from app.jobs import leases
from app.jobs.dispatch import JobDispatcher
from app.jobs.entities import Job
from app.knowledge.entities import IndexGeneration, KnowledgeBase, KnowledgeDocument
from app.knowledge.indexing import JOB_KIND as INDEX_JOB_KIND
from app.knowledge.indexing import IndexingService
from app.models.entities import Model
from app.settings import Settings
from app.tenancy.context import tenant_scope

ORG = 'org_default'
ORG2 = 'org_other'

ALICE = Principal(
    kind='USER', subject_id='alice', organization_id=ORG, user_id='alice',
    permissions=frozenset({'langchat:role:list'}),
)


@pytest.fixture
async def database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "isolation.db"}',
        encryption_master_key=Fernet.generate_key().decode(),
        security_event_retention_seconds=60,
        content_flag_retention_seconds=60,
    )
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add_all([Organization(id=ORG, name='Default'), Organization(id=ORG2, name='Other')])
        await session.flush()
        session.add_all([
            User(id='alice', organization_id=ORG, username='alice', password_hash='x', status=1),
            User(id='carol', organization_id=ORG2, username='carol', password_hash='x', status=1),
            Department(id='dept-own', organization_id=ORG, name='own'),
            Department(id='dept-foreign', organization_id=ORG2, name='foreign'),
            Role(id='role-own', organization_id=ORG, name='own', code='OWN'),
        ])
        await session.flush()
        session.add(KnowledgeBase(
            id='kb-foreign', organization_id=ORG2, owner_id='carol',
            department_id='dept-foreign', name='foreign', visibility='PRIVATE',
        ))
    yield db, settings
    await db.close()


async def _enqueue(db: Database, kind: str, payload: dict, *, org: str = ORG) -> str:
    async with db.sessions.begin() as session:
        job = Job(
            organization_id=org, kind=kind, status='queued',
            payload=json.dumps(payload), attempt=0, max_attempts=3, available_at=now_ms(),
        )
        session.add(job)
        await session.flush()
        return job.id


async def _visible(session, principal: Principal) -> list[str]:
    predicate = await visible_predicate(session, KnowledgeBase, principal, 'read', kind='knowledge')
    return list(await session.scalars(select(KnowledgeBase.id).where(predicate)))


async def test_custom_scope_ids_cannot_reach_another_organization(database):
    db, _ = database
    async with db.sessions.begin() as session:
        session.add(DataScopeGrant(
            organization_id=ORG, subject_type='USER', subject_id='alice',
            resource_kind='knowledge', scope_type='CUSTOM',
            custom_scope_json=json.dumps({'ids': ['kb-foreign']}),
        ))
    async with db.sessions() as session:
        assert await _visible(session, ALICE) == []
        with pytest.raises(PlatformError) as exc:
            await authorize(session, ALICE, 'read', ResourceRef('knowledge', 'kb-foreign'))
    assert exc.value.http_status == 403


async def test_department_scope_ignores_memberships_in_another_organization(database):
    db, _ = database
    async with db.sessions.begin() as session:
        # A stray membership row pointing at another tenant's department.
        session.add(UserDepartment(
            organization_id=ORG, user_id='alice', department_id='dept-foreign',
            is_primary=False,
        ))
        session.add(DataScopeGrant(
            organization_id=ORG, subject_type='USER', subject_id='alice',
            resource_kind='knowledge', scope_type='DEPT',
        ))
    async with db.sessions() as session:
        assert await _visible(session, ALICE) == []


async def test_role_custom_scope_rejects_foreign_department_ids(database):
    db, _ = database
    current = SimpleNamespace(principal=ALICE)
    body = [DataScopeInput(
        resource_kind='knowledge', scope_type='CUSTOM',
        custom_scope={'departmentIds': ['dept-own', 'dept-foreign']},
    )]
    async with db.sessions() as session:
        with pytest.raises(PlatformError) as exc:
            await set_role_data_scopes('role-own', body, session, current)
    assert exc.value.http_status == 400 and 'dept-foreign' in exc.value.message

    ok_body = [DataScopeInput(
        resource_kind='knowledge', scope_type='CUSTOM',
        custom_scope={'departmentIds': ['dept-own']},
    )]
    async with db.sessions.begin() as session:
        await set_role_data_scopes('role-own', ok_body, session, current)


async def test_role_custom_scope_rejects_foreign_resource_ids(database):
    db, _ = database
    current = SimpleNamespace(principal=ALICE)
    body = [DataScopeInput(
        resource_kind='knowledge', scope_type='CUSTOM',
        custom_scope={'ids': ['kb-foreign']},
    )]
    async with db.sessions() as session:
        with pytest.raises(PlatformError) as exc:
            await set_role_data_scopes('role-own', body, session, current)
    assert exc.value.http_status == 400 and 'kb-foreign' in exc.value.message


async def test_retention_cleanup_only_touches_its_own_organization(database):
    db, settings = database
    old = now_ms() - 120_000
    async with db.sessions.begin() as session:
        session.add_all([
            SecurityEvent(organization_id=ORG, action='own', decision='ALLOW', create_time=old),
            SecurityEvent(organization_id=ORG2, action='foreign', decision='ALLOW', create_time=old),
        ])
    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(RETENTION_JOB_KIND, RetentionCleanupJobHandler(settings, db))
    job_id = await _enqueue(db, RETENTION_JOB_KIND, {})
    assert await dispatcher.run_job(job_id, 'worker') == 'handled'
    async with db.sessions() as session:
        remaining = list(await session.scalars(select(SecurityEvent.organization_id)))
    assert remaining == [ORG2]


async def test_cost_alert_job_rejects_payload_naming_another_organization(database):
    db, settings = database
    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(COST_ALERT_JOB_KIND, CostAlertEvaluateJobHandler(settings, db))
    job_id = await _enqueue(db, COST_ALERT_JOB_KIND, {'organizationId': ORG2})
    assert await dispatcher.run_job(job_id, 'worker') == 'failed'


async def test_dispatcher_refuses_to_run_a_job_from_another_tenant_context(database):
    db, settings = database
    dispatcher = JobDispatcher(settings, db)
    dispatcher.registry.register(RETENTION_JOB_KIND, RetentionCleanupJobHandler(settings, db))
    job_id = await _enqueue(db, RETENTION_JOB_KIND, {})
    with tenant_scope(ORG2):
        assert await dispatcher.run_job(job_id, 'worker') is None
    async with db.sessions() as session:
        job = await session.get(Job, job_id)
    # Untouched: not claimed, so the reconciler still owns it.
    assert job.status == 'queued' and job.attempt == 0


async def test_index_job_cannot_build_another_organizations_generation(database):
    db, settings = database
    async with db.sessions.begin() as session:
        session.add(KnowledgeDocument(
            id='doc-foreign', organization_id=ORG2, knowledge_id='kb-foreign',
            owner_id='carol', name='foreign.txt',
        ))
        session.add(Model(
            id='embed-foreign', organization_id=ORG2, name='embed', type='EMBEDDINGS',
            provider='OPENAI', model='text-embedding-3',
        ))
        await session.flush()
        session.add(IndexGeneration(
            id='gen-foreign', organization_id=ORG2, knowledge_id='kb-foreign',
            document_id='doc-foreign', embedding_model_id='embed-foreign', fingerprint='f',
            dimension=3, collection='c',
        ))
    job_id = await _enqueue(db, INDEX_JOB_KIND, {
        'generationId': 'gen-foreign', 'documentId': 'doc-foreign',
    })
    async with db.sessions.begin() as session:
        lease = await leases.claim_job(session, job_id, 'worker', lease_ms=60_000)
    built: list[str] = []

    async def adapter_factory(_db, model, _client):
        built.append(model.id)
        raise AssertionError('embedder must not be built for a foreign generation')

    service = IndexingService(settings, db, adapter_factory=adapter_factory)
    result = await service.run_claimed(job_id, lease)
    assert result.status == 'failed' and built == []
    async with db.sessions() as session:
        job = await session.get(Job, job_id)
        generation = await session.get(IndexGeneration, 'gen-foreign')
    assert job.status == 'failed'
    assert generation.status == 'building'
