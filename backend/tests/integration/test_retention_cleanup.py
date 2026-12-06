"""A2: physical retention cleanup — switch, dry-run, boundaries, FK order, storage.

These run against a throwaway SQLite database with every ORM table created, exactly like
the other integration suites. PostgreSQL-only saver-table deletion is not exercised here
(the helper is a no-op off PostgreSQL); checkpoint *reference* retention still is.
"""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import app.main  # noqa: F401  loads every ORM module so Base.metadata is complete
from app.auth.entities import Organization, User
from app.db import Base, Database
from app.files.entities import StoredFile
from app.governance.entities import SecurityEvent
from app.observability.entities import ModelCall
from app.retention.cleanup import RetentionCleanupService
from app.runtime.entities import Run, RunCheckpointRef, RunEventRow
from app.settings import Settings
from app.tenancy.entities import CheckpointThread
from app.workspace.entities import Workspace, WorkspaceFile

ORG = 'org_default'
DAY = 86_400_000
NOW = 2_000_000_000_000


def _settings(tmp_path, **overrides) -> Settings:
    base = dict(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "retention.db"}',
        encryption_master_key=Fernet.generate_key().decode(),
        file_root=str(tmp_path / 'files'),
        retention_enabled=True,
        retention_batch_size=200,
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
async def database(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings)
    async with db.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with db.sessions.begin() as session:
        session.add(Organization(id=ORG, name='Default'))
        await session.flush()
        session.add(User(id='u1', organization_id=ORG, username='u1', password_hash='x', status=1))
    yield db, settings
    await db.close()


async def _scalar_ids(db, model) -> list[str]:
    async with db.sessions() as session:
        return list(await session.scalars(select(model.id)))


async def _add_memory(db, *, org=ORG, scope='PRIVATE', expires_at=None, create_time=0,
                      embedding=False):
    from app.memory.entities import Memory, MemoryEmbedding

    async with db.sessions.begin() as session:
        memory = Memory(
            organization_id=org, owner_id='u1', scope=scope, kind='FACT',
            content='secret', status='ACTIVE', expires_at=expires_at,
            create_time=create_time, update_time=create_time,
        )
        session.add(memory)
        await session.flush()
        if embedding:
            session.add(MemoryEmbedding(
                memory_id=memory.id, organization_id=org, namespace='memory',
                model_fingerprint='m', dimension=3, embedding='[1,2,3]',
            ))
        return memory.id


async def _add_run(db, run_id: str, *, status='COMPLETED', thread='t-1'):
    async with db.sessions.begin() as session:
        session.add(Run(
            id=run_id, organization_id=ORG, principal_id='u1', status=status,
            checkpoint_thread_id=thread,
        ))


async def test_disabled_master_switch_deletes_nothing(database):
    db, settings = database
    cutoff = NOW - 180 * DAY
    await _add_memory(db, create_time=cutoff - DAY)
    await _add_run(db, 'r1')
    async with db.sessions.begin() as session:
        session.add(RunEventRow(
            id='ev1', run_id='r1', organization_id=ORG, principal_id='u1',
            seq=1, type='x', payload='{}', create_time=NOW - 365 * DAY,
        ))
    settings = settings.model_copy(update={'retention_enabled': False})
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['status'] == 'disabled'
    assert await _scalar_ids(db, RunEventRow) == ['ev1']


async def test_dry_run_counts_without_deleting(database):
    db, settings = database
    settings = settings.model_copy(update={'retention_dry_run': True})
    cutoff = NOW - 180 * DAY
    await _add_memory(db, create_time=cutoff - DAY, embedding=True)
    await _add_run(db, 'r1')
    async with db.sessions.begin() as session:
        session.add(RunEventRow(
            id='ev1', run_id='r1', organization_id=ORG, principal_id='u1',
            seq=1, type='x', payload='{}', create_time=NOW - 365 * DAY,
        ))
        session.add(ModelCall(
            id='mc1', run_id='r1', organization_id=ORG, provider='p', model='m',
            create_time=NOW - 365 * DAY,
        ))
        session.add(SecurityEvent(
            id='se1', organization_id=ORG, action='a', decision='ALLOW',
            create_time=NOW - 365 * DAY,
        ))
        session.add(StoredFile(
            id='oss1', organization_id=ORG, owner_id='u1', purpose='ATTACHMENT',
            object_key='k1', original_filename='a.txt', media_type='text/plain',
            size=1, sha256='0' * 64,
        ))
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['dryRun'] is True
    assert report['counts']['memory'] == 1
    assert report['counts']['memoryEmbeddings'] == 1
    assert report['counts']['runEvents'] == 1
    assert report['counts']['modelCalls'] == 1
    assert report['counts']['securityEvents'] == 1
    assert report['counts']['ossObjects'] == 1
    # Nothing was actually removed.
    from app.memory.entities import Memory, MemoryEmbedding
    assert len(await _scalar_ids(db, Memory)) == 1
    assert len(await _scalar_ids(db, MemoryEmbedding)) == 1
    assert await _scalar_ids(db, RunEventRow) == ['ev1']
    assert await _scalar_ids(db, StoredFile) == ['oss1']


async def test_exact_boundary_deletes_and_one_ms_later_retains(database):
    db, settings = database
    memory_cut = NOW - 180 * DAY
    event_cut = NOW - 90 * DAY
    model_cut = NOW - 365 * DAY
    await _add_memory(db, create_time=memory_cut)          # exactly expired -> delete
    await _add_memory(db, create_time=memory_cut + 1)      # expired by 1ms less -> keep
    await _add_run(db, 'r1')
    async with db.sessions.begin() as session:
        session.add_all([
            RunEventRow(
                id='ev-exp', run_id='r1', organization_id=ORG, principal_id='u1',
                seq=1, type='x', payload='{}', create_time=event_cut,
            ),
            RunEventRow(
                id='ev-keep', run_id='r1', organization_id=ORG, principal_id='u1',
                seq=2, type='x', payload='{}', create_time=event_cut + 1,
            ),
            ModelCall(
                id='mc-exp', run_id='r1', organization_id=ORG, provider='p', model='m',
                create_time=model_cut,
            ),
            ModelCall(
                id='mc-keep', run_id='r1', organization_id=ORG, provider='p', model='m',
                create_time=model_cut + 1,
            ),
        ])
    await RetentionCleanupService(settings, db).run(now=NOW)
    assert set(await _scalar_ids(db, RunEventRow)) == {'ev-keep'}
    assert set(await _scalar_ids(db, ModelCall)) == {'mc-keep'}
    from app.memory.entities import Memory
    assert len(await _scalar_ids(db, Memory)) == 1


async def test_org_shared_memory_is_skipped_and_counted(database):
    db, settings = database
    cutoff = NOW - 180 * DAY
    await _add_memory(db, scope='PRIVATE', create_time=cutoff - DAY)
    await _add_memory(db, scope='ORG', create_time=cutoff - DAY)
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['skipped']['orgSharedMemory'] == 1
    from app.memory.entities import Memory
    async with db.sessions() as session:
        rows = list(await session.scalars(select(Memory.scope)))
    assert rows == ['ORG']


async def test_batches_delete_everything_with_embedding_child_first(database):
    db, settings = database
    settings = settings.model_copy(update={'retention_batch_size': 1})
    cutoff = NOW - 180 * DAY
    for _ in range(3):
        await _add_memory(db, create_time=cutoff - DAY, embedding=True)
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['counts']['memory'] == 3
    from app.memory.entities import Memory, MemoryEmbedding
    assert await _scalar_ids(db, Memory) == []
    assert await _scalar_ids(db, MemoryEmbedding) == []


async def test_checkpoint_ref_shared_with_active_run_is_kept(database):
    db, settings = database
    checkpoint_cut = NOW - 7 * DAY
    await _add_run(db, 'r-done', status='COMPLETED', thread='shared')
    await _add_run(db, 'r-active', status='RUNNING', thread='shared')
    await _add_run(db, 'r-done-2', status='COMPLETED', thread='solo')
    async with db.sessions.begin() as session:
        session.add_all([
            RunCheckpointRef(
                organization_id=ORG, run_id='r-done', checkpoint_id='c1',
                updated_at=checkpoint_cut - DAY,
            ),
            RunCheckpointRef(
                organization_id=ORG, run_id='r-done-2', checkpoint_id='c2',
                updated_at=checkpoint_cut - DAY,
            ),
            RunCheckpointRef(
                organization_id=ORG, run_id='r-active', checkpoint_id='c3',
                updated_at=checkpoint_cut - DAY,
            ),
            CheckpointThread(
                organization_id=ORG, thread_id='shared', run_id='r-done',
                scope='WORKFLOW', created_at=checkpoint_cut - DAY,
            ),
            CheckpointThread(
                organization_id=ORG, thread_id='solo', run_id='r-done-2',
                scope='WORKFLOW', created_at=checkpoint_cut - DAY,
            ),
        ])
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    async with db.sessions() as session:
        remaining = set(await session.scalars(select(RunCheckpointRef.run_id)))
        threads = set(await session.scalars(select(CheckpointThread.thread_id)))
    assert remaining == {'r-done', 'r-active'}
    # The shared thread stays mapped while the active run may still resume from it.
    assert threads == {'shared'}
    assert report['counts']['checkpointRefs'] == 1
    assert report['counts']['checkpointThreads'] == 1


async def test_checkpoint_ref_shared_with_recent_terminal_run_is_kept(database):
    db, settings = database
    checkpoint_cut = NOW - 7 * DAY
    await _add_run(db, 'r-old', status='COMPLETED', thread='shared')
    await _add_run(db, 'r-recent', status='COMPLETED', thread='shared')
    async with db.sessions.begin() as session:
        session.add_all([
            RunCheckpointRef(
                organization_id=ORG, run_id='r-old', checkpoint_id='c1',
                updated_at=checkpoint_cut - DAY,
            ),
            RunCheckpointRef(
                organization_id=ORG, run_id='r-recent', checkpoint_id='c2',
                updated_at=checkpoint_cut + DAY,
            ),
        ])
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    async with db.sessions() as session:
        remaining = set(await session.scalars(select(RunCheckpointRef.run_id)))
    assert remaining == {'r-recent'}
    assert report['counts']['checkpointRefs'] == 1


async def test_local_object_bytes_and_rows_are_deleted(database, tmp_path):
    db, settings = database
    workspace_cut = NOW - 90 * DAY
    storage_dir = tmp_path / 'files'
    storage_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / 'dead').write_bytes(b'x')
    async with db.sessions.begin() as session:
        session.add(StoredFile(
            id='oss-dead', organization_id=ORG, owner_id='u1', purpose='ATTACHMENT',
            object_key='dead', original_filename='a.txt', media_type='text/plain',
            size=1, sha256='0' * 64, platform='LOCAL', create_time=workspace_cut - DAY,
        ))
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['counts']['ossObjects'] == 1
    assert await _scalar_ids(db, StoredFile) == []
    assert not (storage_dir / 'dead').exists()


async def test_unconfigured_external_storage_skips_and_logs(database):
    db, settings = database
    settings = settings.model_copy(update={'file_storage': 'S3'})
    workspace_cut = NOW - 90 * DAY
    async with db.sessions.begin() as session:
        session.add(StoredFile(
            id='oss-s3', organization_id=ORG, owner_id='u1', purpose='ATTACHMENT',
            object_key='k', original_filename='a.txt', media_type='text/plain',
            size=1, sha256='0' * 64, platform='S3', create_time=workspace_cut - DAY,
        ))
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['skipped']['objectStorage'] == 'FILE_STORAGE_NOT_CONFIGURED'
    assert await _scalar_ids(db, StoredFile) == ['oss-s3']


async def test_workspace_files_then_objects_then_workspaces(database):
    db, settings = database
    workspace_cut = NOW - 90 * DAY
    async with db.sessions.begin() as session:
        session.add(Workspace(
            id='ws1', organization_id=ORG, owner_id='u1', name='w1', status='ACTIVE',
            create_time=workspace_cut - DAY, update_time=workspace_cut - DAY,
        ))
        session.add(StoredFile(
            id='oss-ws', organization_id=ORG, owner_id='u1', purpose='WORKSPACE',
            object_key='ws-key', original_filename='a.txt', media_type='text/plain',
            size=1, sha256='0' * 64, platform='LOCAL', create_time=workspace_cut - DAY,
        ))
        await session.flush()
        session.add(WorkspaceFile(
            id='wf1', organization_id=ORG, workspace_id='ws1', oss_id='oss-ws',
            path='/a.txt', name='a.txt', media_type='text/plain', size=1, kind='INPUT',
            create_time=workspace_cut - DAY,
        ))
    report = await RetentionCleanupService(settings, db).run(now=NOW)
    assert report['counts']['workspaceFiles'] == 1
    assert report['counts']['ossObjects'] == 1
    assert report['counts']['workspaces'] == 1
    assert await _scalar_ids(db, WorkspaceFile) == []
    assert await _scalar_ids(db, StoredFile) == []
    assert await _scalar_ids(db, Workspace) == []
