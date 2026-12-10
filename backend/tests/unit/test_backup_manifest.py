"""Manifest contract: layout, staging/publish, digests, validation, safe deletion."""

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import pytest

from app.backup import cli
from app.backup.crypto import (
    ENCRYPTOR_AES,
    EncryptionResult,
    EncryptorSpec,
    key_fingerprint,
)
from app.backup.manifest import (
    KIND,
    BackupManifestError,
    BackupStaleError,
    artifact_entry,
    backup_directories,
    build_manifest,
    ensure_fresh,
    file_digest,
    latest_backup,
    manifest_backup_key_fingerprint,
    manifest_info,
    new_staging_dir,
    now_ms,
    publish,
    read_manifest,
    reject_stale,
    remove_tree,
    utc_iso,
    write_manifest,
)
from app.backup.sources import BackupSourceError, FilePlan
from app.settings import Settings

RESULT = EncryptionResult(
    encryptor='aes-256-gcm', suffix='.enc', stored_bytes=10, stored_sha256='a' * 64,
    plaintext_bytes=7, plaintext_sha256='b' * 64,
)


def _manifest(created_at: int = 1_700_000_000_000) -> dict:
    return build_manifest(
        created_at=created_at,
        code_head='0035_knowledge_hnsw_index',
        database_revision='0035_knowledge_hnsw_index',
        encryptor='aes-256-gcm',
        database='langnexa',
        database_host='127.0.0.1',
        encryption_active_version='v1',
        retention_days=30,
        artifacts=[artifact_entry('database.dump.enc', 'database', RESULT)],
        skipped=[{'kind': 's3', 'reason': 'not configured'}],
    )


def test_staging_is_hidden_and_publish_is_atomic(tmp_path):
    staging, final = new_staging_dir(tmp_path)

    assert staging.parent == tmp_path
    assert staging.is_dir()
    assert staging.name.startswith('.' + final.name)
    assert not final.exists()

    (staging / 'manifest.json').write_text('{}', encoding='utf-8')
    publish(staging, final)
    assert final.is_dir()
    assert not staging.exists()


def test_publish_refuses_existing_destination(tmp_path):
    staging, final = new_staging_dir(tmp_path)
    final.mkdir()
    with pytest.raises(BackupManifestError):
        publish(staging, final)


def test_manifest_roundtrip_and_info(tmp_path):
    directory = tmp_path / 'backup'
    directory.mkdir()
    manifest = _manifest()
    write_manifest(directory, manifest)

    assert read_manifest(directory) == json.loads(json.dumps(manifest))
    info = manifest_info(directory)
    assert info.created_at == manifest['createdAt']
    assert info.revision == '0035_knowledge_hnsw_index'
    assert info.database == 'langnexa'
    assert manifest['kind'] == KIND
    assert manifest['source'] == {'database': 'langnexa', 'databaseHost': '127.0.0.1'}


def test_manifest_rejects_unrelated_directories_and_bad_artifact_names(tmp_path):
    with pytest.raises(BackupManifestError):
        read_manifest(tmp_path)

    directory = tmp_path / 'x'
    directory.mkdir()
    (directory / 'manifest.json').write_text('{"kind": "something-else"}', encoding='utf-8')
    with pytest.raises(BackupManifestError):
        read_manifest(directory)

    for bad in ('../escape.enc', 'a/b.enc', 'a\\b.enc', ''):
        with pytest.raises(BackupManifestError):
            artifact_entry(bad, 'database', RESULT)


def test_manifest_rejects_incomplete_entries(tmp_path):
    directory = tmp_path / 'x'
    directory.mkdir()
    broken = _manifest()
    broken['artifacts'] = [{'kind': 'database'}]
    (directory / 'manifest.json').write_text(json.dumps(broken), encoding='utf-8')
    with pytest.raises(BackupManifestError):
        read_manifest(directory)


def test_artifact_entry_records_encrypted_flag_and_digests():
    entry = artifact_entry(
        'database.dump.enc', 'database', RESULT, extra={'format': 'pg_dump-custom'},
    )
    assert entry['encrypted'] is True
    assert entry['encryptor'] == 'aes-256-gcm'
    assert entry['storedSha256'] == 'a' * 64
    assert entry['plaintextSha256'] == 'b' * 64
    assert entry['format'] == 'pg_dump-custom'


def test_backup_directories_ignores_files_and_unrelated_dirs(tmp_path):
    (tmp_path / 'notes').mkdir()
    (tmp_path / 'notes' / 'README.txt').write_text('not a backup', encoding='utf-8')
    for name, created_at in (('first', 1_700_000_000_000), ('second', 1_700_000_100_000)):
        directory = tmp_path / name
        directory.mkdir()
        write_manifest(directory, _manifest(created_at))

    found = {path.name for path in backup_directories(tmp_path)}
    assert found == {'first', 'second'}
    assert latest_backup(tmp_path).name == 'second'
    assert backup_directories(tmp_path / 'missing') == []


def test_latest_backup_uses_manifest_time_not_directory_mtime(tmp_path):
    older = tmp_path / 'a-older'
    older.mkdir()
    write_manifest(older, _manifest(1_000))
    newer = tmp_path / 'z-newer'
    newer.mkdir()
    write_manifest(newer, _manifest(9_000))
    now = time.time()
    os.utime(older, (now, now))

    assert latest_backup(tmp_path).name == 'z-newer'


def test_remove_tree_refuses_outside_root(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    inside = root / 'one'
    inside.mkdir()
    (inside / 'f').write_text('x', encoding='utf-8')
    outside = tmp_path / 'outside'
    outside.mkdir()

    with pytest.raises(BackupManifestError):
        remove_tree(root, root)
    with pytest.raises(BackupManifestError):
        remove_tree(outside, root)

    remove_tree(inside, root)
    assert not inside.exists()
    assert outside.exists()


def test_file_digest_and_utc_iso(tmp_path):
    path = tmp_path / 'x'
    path.write_bytes(b'abc')
    assert file_digest(path) == (3, hashlib.sha256(b'abc').hexdigest())
    assert utc_iso(0) == '1970-01-01T00:00:00Z'


def test_manifest_contains_no_secret_fields():
    manifest = _manifest()
    text = json.dumps(manifest).lower()
    assert 'password' not in text
    assert 'ciphertext' not in text
    assert 'backup_encryption_key' not in text
    assert manifest['artifacts'][0]['encrypted'] is True
    assert isinstance(manifest['source']['database'], str)


def test_run_backup_records_the_active_encryption_version(tmp_path, monkeypatch):
    """Regression: the manifest used to record the legacy ``encryption_key_version``."""
    settings = Settings(
        _env_file=None,
        database_url='sqlite+aiosqlite:///unused.db',
        backup_root=str(tmp_path / 'root'),
        encryption_keys='v1:legacy-key,v2:active-key',
        encryption_key_version='v1',
        encryption_active_version='v2',
    )
    assert settings.encryption_key_version == 'v1'
    assert settings.active_encryption_version == 'v2'

    args = argparse.Namespace(
        out_dir='', database_url='', pg_container=None, files_source='none',
        retention_days=30, encryptor='', no_prune=True, prune_dry_run=False,
    )
    spec = EncryptorSpec(ENCRYPTOR_AES, key=b'k' * 32)

    def fake_encrypt(chunks, path, _spec):
        payload = b''.join(chunks)
        path.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        return EncryptionResult(
            encryptor=ENCRYPTOR_AES, suffix='.enc', stored_bytes=len(payload),
            stored_sha256=digest, plaintext_bytes=len(payload), plaintext_sha256=digest,
        )

    monkeypatch.setattr(cli, '_encryptor_for_backup', lambda _args, _settings: spec)
    monkeypatch.setattr(cli, 'database_revision', lambda url, container=None: ('0035_test', ''))
    monkeypatch.setattr(cli, 'pg_dump_chunks', lambda url, container=None: iter([b'row']))
    monkeypatch.setattr(cli, 'encrypt_stream', fake_encrypt)
    monkeypatch.setattr(
        cli, 'resolve_files_plan', lambda _settings, _requested: FilePlan('none', reason='none'),
    )
    monkeypatch.setattr(cli, 's3_configured', lambda _settings: False)

    summary = cli.run_backup(args, settings)
    assert summary['status'] == 'PASS', summary
    manifest = read_manifest(Path(summary['directory']))
    assert manifest['settings']['encryptionKeyVersion'] == 'v2'
    assert manifest['settings']['retentionDays'] == 30
    # The manifest names the key that produced the artifacts without revealing it.
    assert manifest_backup_key_fingerprint(manifest) == key_fingerprint(spec)
    assert manifest['backupKey']['encryptor'] == ENCRYPTOR_AES
    assert 'k' * 32 not in json.dumps(manifest)


def test_reject_stale_accepts_fresh_and_rejects_old():
    now = 1_800_000_000_000
    reject_stale(now - 3_600_000, 48 * 3_600_000, now=now)
    with pytest.raises(BackupStaleError, match='过期'):
        reject_stale(now - 49 * 3_600_000, 48 * 3_600_000, now=now)
    # None/0 disables the check for the explicit opt-in.
    reject_stale(now - 999 * 3_600_000, None, now=now)
    reject_stale(now - 999 * 3_600_000, 0, now=now)


def test_latest_backup_rejects_a_stale_newest_backup(tmp_path):
    directory = tmp_path / 'old'
    directory.mkdir()
    write_manifest(directory, _manifest(now_ms() - 49 * 3_600_000))

    with pytest.raises(BackupStaleError, match='过期'):
        latest_backup(tmp_path, max_age_ms=48 * 3_600_000)
    assert latest_backup(tmp_path, max_age_ms=None) == directory


def test_ensure_fresh_rejects_a_stale_manifest(tmp_path):
    directory = tmp_path / 'old'
    directory.mkdir()
    write_manifest(directory, _manifest(now_ms() - 49 * 3_600_000))

    with pytest.raises(BackupStaleError):
        ensure_fresh(directory, 48 * 3_600_000)
    assert ensure_fresh(directory, None)['kind'] == KIND


def _recording_alert(tmp_path) -> tuple[str, Path]:
    """An alert command that records the report path it was given."""
    marker = tmp_path / 'alerted.txt'
    script = tmp_path / 'record_alert.py'
    script.write_text(
        'import pathlib, sys\n'
        'pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding="utf-8")\n',
        encoding='utf-8',
    )
    command = f'"{sys.executable}" "{script}" "{marker}"'
    return command, marker


def test_run_backup_failure_invokes_the_configured_alert(tmp_path, monkeypatch):
    alert, marker = _recording_alert(tmp_path)
    root = tmp_path / 'root'
    monkeypatch.setattr(cli, 'Settings', lambda: Settings(_env_file=None))
    monkeypatch.setattr(
        cli, 'run_backup',
        lambda _args, _settings: (_ for _ in ()).throw(BackupSourceError('pg_dump 不可用')),
    )

    exit_code = cli.main(['backup', '--out-dir', str(root), '--alert-command', alert])

    assert exit_code == cli.EXIT_FAIL
    report_path = Path(marker.read_text(encoding='utf-8'))
    assert report_path.is_file()
    payload = json.loads(report_path.read_text(encoding='utf-8'))
    assert payload['status'] == 'FAIL'
    assert 'pg_dump' in payload['error']


def test_run_verify_failure_invokes_the_configured_alert(tmp_path, monkeypatch):
    alert, marker = _recording_alert(tmp_path)
    backup = tmp_path / 'backup'
    backup.mkdir()
    write_manifest(backup, _manifest(now_ms()))  # artifact file is intentionally absent
    monkeypatch.setattr(cli, 'Settings', lambda: Settings(_env_file=None))

    exit_code = cli.main([
        'verify', '--backup-dir', str(backup),
        '--out-dir', str(tmp_path / 'root'), '--alert-command', alert,
    ])

    assert exit_code == cli.EXIT_FAIL
    report_path = Path(marker.read_text(encoding='utf-8'))
    assert report_path.is_file()
    assert json.loads(report_path.read_text(encoding='utf-8'))['status'] == 'FAIL'


def test_legacy_v1_manifest_still_reads(tmp_path):
    """Old manifests kept the legacy label; the read path must stay tolerant."""
    directory = tmp_path / 'legacy'
    directory.mkdir()
    legacy = {
        'schemaVersion': 1,
        'kind': KIND,
        'createdAt': 1_600_000_000_000,
        'createdAtIso': '2020-09-13T12:26:40Z',
        'alembicRevision': '0001_legacy_head',
        'encryptor': 'aes-256-gcm',
        'source': {'database': 'langnexa', 'databaseHost': '127.0.0.1'},
        'settings': {'encryptionKeyVersion': 'v1', 'retentionDays': 7},
        'artifacts': [
            {
                'name': 'database.dump.enc', 'kind': 'database', 'encrypted': True,
                'plaintextBytes': 1, 'plaintextSha256': 'a' * 64,
                'storedBytes': 2, 'storedSha256': 'b' * 64,
            },
        ],
        'skipped': [],
    }
    write_manifest(directory, legacy)

    assert read_manifest(directory) == legacy
    info = manifest_info(directory)
    assert info.created_at == legacy['createdAt']
    assert info.revision == '0001_legacy_head'