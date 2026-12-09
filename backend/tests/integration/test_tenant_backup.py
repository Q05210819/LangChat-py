"""Wave 5-D database-backed tests for the per-tenant backup / restore / export CLI.

A throwaway SQLite database and a local storage root are created directly (no app
lifespan). The tests exercise the real SQL/hash/file paths:

* a full backup -> verify -> delete -> restore round-trip that preserves row counts,
  encrypted credential ciphertext and stored-file bytes for org A while org B is
  untouched;
* the redacted DSAR export never leaks ciphertext;
* every failure mode is an explicit non-zero failure, not a silent partial result.
"""

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

import app.main  # noqa: F401  registers every ORM table for create_all
from app.api.errors import PlatformError
from app.auth.entities import Account, Credential, Organization, User
from app.db import Base, Database
from app.files.entities import StoredFile
from app.runtime.entities import Run
from app.settings import Settings
from app.tenancy import backup
from app.tenancy.backup import (
    backup_tenant,
    export_tenant,
    restore_backup,
    verify_backup,
)
from app.tenancy.entities import CheckpointThread
from app.tenancy.export import line


async def _make_database(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "backup.db"}',
        file_root=tmp_path / 'files',
    )
    database = Database(settings)
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    return settings, database


async def _seed_org(db, settings, org_id, *, ciphertext, file_bytes, thread_id):
    account = Account(email=f'{org_id}@example.com', password_hash=f'hash-{org_id}')
    db.add(account)
    await db.flush()
    db.add(Organization(id=org_id, name=org_id, slug=org_id, owner_account_id=account.id))
    await db.flush()
    user = User(organization_id=org_id, username='member', account_id=account.id)
    db.add(user)
    await db.flush()
    db.add(Credential(
        organization_id=org_id, purpose='llm', ciphertext=ciphertext, key_version='v1',
    ))
    object_key = f'{org_id}-obj.bin'
    db.add(StoredFile(
        organization_id=org_id, owner_id=user.id, purpose='test', object_key=object_key,
        original_filename='payload.bin', media_type='application/octet-stream',
        size=len(file_bytes), sha256=hashlib.sha256(file_bytes).hexdigest(), platform='LOCAL',
    ))
    run = Run(
        organization_id=org_id, principal_id=user.id, status='SUCCEEDED',
        checkpoint_thread_id=thread_id,
    )
    db.add(run)
    await db.flush()
    db.add(CheckpointThread(organization_id=org_id, thread_id=thread_id, run_id=run.id, scope='run'))
    target = Path(settings.file_root) / object_key
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(file_bytes)
    return object_key


async def _seed_both(database, settings):
    async with database.sessions.begin() as db:
        key_a = await _seed_org(
            db, settings, 'org_a', ciphertext='CT-A', file_bytes=b'payload-A', thread_id='thread-a',
        )
        key_b = await _seed_org(
            db, settings, 'org_b', ciphertext='CT-B', file_bytes=b'payload-B', thread_id='thread-b',
        )
    return key_a, key_b


async def _delete_org(database, org_id):
    # Delete child rows first so the wipe never depends on SQLite cascade ordering.
    async with database.sessions.begin() as db:
        for table in reversed(backup.export_tables()):
            condition = (
                table.c.organization_id == org_id if 'organization_id' in table.c
                else table.c.id == org_id
            )
            await db.execute(table.delete().where(condition))


async def _count(database, table_name, org_id):
    table = Base.metadata.tables[table_name]
    condition = (
        table.c.organization_id == org_id if 'organization_id' in table.c else table.c.id == org_id
    )
    async with database.sessions() as db:
        return int(await db.scalar(select(func.count()).select_from(table).where(condition)) or 0)


async def test_backup_verify_restore_round_trip(tmp_path):
    settings, database = await _make_database(tmp_path)
    settings = settings.model_copy(update={'encryption_master_key': 'test-master-key'})
    key_a, _key_b = await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        result = await backup_tenant(settings, database, 'org_a', str(out))
        assert result.files_excluded is False
        assert result.files == 1
        assert (out / backup.MANIFEST_NAME).is_file()

        verified = await verify_backup(settings, database, str(out))
        assert verified.organization_id == 'org_a'
        assert verified.files == 1
        assert verified.rows >= 4

        original_bytes = (Path(settings.file_root) / key_a).read_bytes()

        # Take org A away completely, including its local object bytes.
        await _delete_org(database, 'org_a')
        (Path(settings.file_root) / key_a).unlink()
        assert await _count(database, 'organizations', 'org_a') == 0
        assert not (Path(settings.file_root) / key_a).exists()

        restored = await restore_backup(settings, database, str(out), 'org_a')
        assert restored.organization_id == 'org_a'

        async with database.sessions() as db:
            ciphertext = await db.scalar(
                select(Credential.ciphertext).where(Credential.organization_id == 'org_a'),
            )
        assert ciphertext == 'CT-A'
        assert await _count(database, 'aigc_run', 'org_a') == 1
        assert await _count(database, 'aigc_oss', 'org_a') == 1
        assert (Path(settings.file_root) / key_a).read_bytes() == original_bytes

        # Org B is untouched throughout.
        async with database.sessions() as db:
            b_ciphertext = await db.scalar(
                select(Credential.ciphertext).where(Credential.organization_id == 'org_b'),
            )
        assert b_ciphertext == 'CT-B'
        assert await _count(database, 'aigc_run', 'org_b') == 1
    finally:
        await database.close()


async def _backup_with_rotated_credentials(tmp_path):
    settings, database = await _make_database(tmp_path)
    settings = settings.model_copy(update={'encryption_master_key': 'test-master-key'})
    await _seed_both(database, settings)
    async with database.sessions.begin() as db:
        db.add(Credential(
            organization_id='org_a', purpose='embedding', ciphertext='CT-A2', key_version='v2',
        ))
    out = tmp_path / 'backup_rotated'
    await backup_tenant(settings, database, 'org_a', str(out))
    return settings, database, out


async def test_backup_records_every_credential_key_version(tmp_path):
    settings, database, out = await _backup_with_rotated_credentials(tmp_path)
    try:
        manifest = json.loads((out / backup.MANIFEST_NAME).read_text(encoding='utf-8'))
        assert manifest['encryptionKeyVersions'] == ['v1', 'v2']
        # Scalar kept for older readers; it is the highest version, not the whole story.
        assert manifest['encryptionKeyVersion'] == 'v2'
    finally:
        await database.close()


async def test_restore_preflight_rejects_incomplete_key_ring_before_writing(tmp_path):
    settings, database, out = await _backup_with_rotated_credentials(tmp_path)
    try:
        await _delete_org(database, 'org_a')
        # The ring only has v2; the backup also contains v1 credentials.
        incomplete = settings.model_copy(
            update={
                'encryption_master_key': '',
                'encryption_keys': 'v2:only-v2-key',
            },
        )
        with pytest.raises(PlatformError) as caught:
            await restore_backup(incomplete, database, str(out), 'org_a')
        assert caught.value.code == 'TENANT_RESTORE_KEY_MISSING'
        assert 'v1' in caught.value.message
        # Version labels only; no key material in the error.
        assert 'only-v2-key' not in caught.value.message
        # Nothing was written: the preflight runs before the restore transaction.
        assert await _count(database, 'organizations', 'org_a') == 0
        assert await _count(database, 'credentials', 'org_a') == 0
    finally:
        await database.close()


async def test_restore_preflight_accepts_a_ring_covering_all_versions(tmp_path):
    settings, database, out = await _backup_with_rotated_credentials(tmp_path)
    try:
        await _delete_org(database, 'org_a')
        complete = settings.model_copy(
            update={
                'encryption_master_key': '',
                'encryption_keys': 'v1:old-key,v2:new-key',
            },
        )
        restored = await restore_backup(complete, database, str(out), 'org_a')
        assert restored.organization_id == 'org_a'
        assert await _count(database, 'credentials', 'org_a') == 2
    finally:
        await database.close()


async def test_restore_reactivates_lifecycle_state(tmp_path):
    settings, database = await _make_database(tmp_path)
    settings = settings.model_copy(update={'encryption_master_key': 'test-master-key'})
    await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        # Simulate a soft-deleted tenant before the wipe.
        async with database.sessions.begin() as db:
            await db.execute(
                text(
                    "UPDATE organizations SET lifecycle_state='DELETED', deleted_at=123 "
                    "WHERE id='org_a'",
                ),
            )
        await _delete_org(database, 'org_a')
        await restore_backup(settings, database, str(out), 'org_a')
        async with database.sessions() as db:
            state = await db.scalar(
                select(Organization.lifecycle_state).where(Organization.id == 'org_a'),
            )
            deleted_at = await db.scalar(
                select(Organization.deleted_at).where(Organization.id == 'org_a'),
            )
        assert state == 'ACTIVE'
        assert deleted_at is None
    finally:
        await database.close()


async def test_export_is_redacted_and_hides_ciphertext(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    try:
        out_file = tmp_path / 'export_a.ndjson'
        await export_tenant(settings, database, 'org_a', str(out_file))
        content = out_file.read_text(encoding='utf-8')
        assert 'CT-A' not in content
        assert 'payload-A' not in content
        records = [json.loads(row) for row in content.splitlines() if row.strip()]
        assert records[0]['type'] == 'manifest'
        credential_rows = [r for r in records if r.get('table') == 'credentials']
        assert credential_rows
        for record in credential_rows:
            assert 'ciphertext' not in record['row']
    finally:
        await database.close()


async def test_backup_refuses_existing_target(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    try:
        (tmp_path / 'taken').mkdir()
        with pytest.raises(PlatformError) as excinfo:
            await backup_tenant(settings, database, 'org_a', str(tmp_path / 'taken'))
        assert excinfo.value.code == 'TENANT_BACKUP_TARGET_EXISTS'
    finally:
        await database.close()


async def test_backup_unknown_org_fails(tmp_path):
    settings, database = await _make_database(tmp_path)
    try:
        with pytest.raises(PlatformError) as excinfo:
            await backup_tenant(settings, database, 'org_missing', str(tmp_path / 'none'))
        assert excinfo.value.code == 'TENANT_NOT_FOUND'
    finally:
        await database.close()


async def test_verify_detects_tampered_data(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        with (out / backup.DATA_NAME).open('a', encoding='utf-8', newline='\n') as handle:
            handle.write(line({'type': 'table', 'table': 'organizations', 'row': {'id': 'ghost'}}))
        with pytest.raises(PlatformError) as excinfo:
            await verify_backup(settings, database, str(out))
        assert excinfo.value.code == 'TENANT_BACKUP_INTEGRITY'
    finally:
        await database.close()


async def test_verify_detects_missing_file(tmp_path):
    settings, database = await _make_database(tmp_path)
    key_a, _key_b = await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        (out / backup.FILES_DIR / key_a).unlink()
        with pytest.raises(PlatformError) as excinfo:
            await verify_backup(settings, database, str(out))
        assert excinfo.value.code == 'TENANT_BACKUP_FILE_MISSING'
    finally:
        await database.close()


async def test_restore_refuses_existing_org(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        with pytest.raises(PlatformError) as excinfo:
            await restore_backup(settings, database, str(out), 'org_a')
        assert excinfo.value.code == 'TENANT_RESTORE_TARGET_EXISTS'
    finally:
        await database.close()


async def test_restore_rejects_org_mismatch(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        with pytest.raises(PlatformError) as excinfo:
            await restore_backup(settings, database, str(out), 'org_b')
        assert excinfo.value.code == 'TENANT_RESTORE_ORG_MISMATCH'
    finally:
        await database.close()


async def test_restore_refuses_missing_global_account(tmp_path):
    settings, database = await _make_database(tmp_path)
    settings = settings.model_copy(update={'encryption_master_key': 'test-master-key'})
    await _seed_both(database, settings)
    try:
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        await _delete_org(database, 'org_a')
        async with database.sessions.begin() as db:
            await db.execute(text("DELETE FROM accounts WHERE email='org_a@example.com'"))
        with pytest.raises(PlatformError) as excinfo:
            await restore_backup(settings, database, str(out), 'org_a')
        assert excinfo.value.code == 'TENANT_BACKUP_ACCOUNT_MISSING'
    finally:
        await database.close()


async def test_backup_allow_missing_files_marks_excluded(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    s3_settings = settings.model_copy(update={'file_storage': 'S3'})
    try:
        out = tmp_path / 'backup_missing_files'
        result = await backup_tenant(
            s3_settings, database, 'org_a', str(out), allow_missing_files=True,
        )
        assert result.files_excluded is True
        manifest = json.loads((out / backup.MANIFEST_NAME).read_text(encoding='utf-8'))
        assert manifest['filesExcluded'] is True
        # A backup that excludes files cannot be restored (checked before target presence).
        with pytest.raises(PlatformError) as excinfo:
            await restore_backup(s3_settings, database, str(out), 'org_a')
        assert excinfo.value.code == 'TENANT_RESTORE_INCOMPLETE'
    finally:
        await database.close()


async def test_backup_without_allow_fails_on_unavailable_storage(tmp_path):
    settings, database = await _make_database(tmp_path)
    await _seed_both(database, settings)
    s3_settings = settings.model_copy(update={'file_storage': 'S3'})
    try:
        with pytest.raises(PlatformError) as excinfo:
            await backup_tenant(s3_settings, database, 'org_a', str(tmp_path / 's3'))
        assert excinfo.value.code == 'TENANT_BACKUP_FILES_UNAVAILABLE'
    finally:
        await database.close()


def test_cli_verify_returns_nonzero_on_failure(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        database_url=f'sqlite+aiosqlite:///{tmp_path / "cli.db"}',
        file_root=tmp_path / 'files',
    )
    database = Database(settings)

    async def _setup():
        async with database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with database.sessions.begin() as db:
            await _seed_org(db, settings, 'org_a', ciphertext='CT', file_bytes=b'x', thread_id='t')
        out = tmp_path / 'backup_a'
        await backup_tenant(settings, database, 'org_a', str(out))
        with (out / backup.DATA_NAME).open('a', encoding='utf-8', newline='\n') as handle:
            handle.write(line({'type': 'table', 'table': 'organizations', 'row': {'id': 'ghost'}}))
        return out

    out = asyncio.run(_setup())

    monkeypatch.setattr(backup, 'Settings', lambda *a, **k: settings)
    monkeypatch.setattr(backup, 'Database', lambda *a, **k: database)
    code = backup.main(['verify', '--in-dir', str(out)])
    assert code != 0
