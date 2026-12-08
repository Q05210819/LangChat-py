"""Manifest contract: layout, staging/publish, digests, validation, safe deletion."""

import hashlib
import json
import os
import time

import pytest

from app.backup.crypto import EncryptionResult
from app.backup.manifest import (
    KIND,
    BackupManifestError,
    artifact_entry,
    backup_directories,
    build_manifest,
    file_digest,
    latest_backup,
    manifest_info,
    new_staging_dir,
    publish,
    read_manifest,
    remove_tree,
    utc_iso,
    write_manifest,
)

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
        database='langchat',
        database_host='127.0.0.1',
        encryption_key_version='v1',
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
    assert info.database == 'langchat'
    assert manifest['kind'] == KIND
    assert manifest['source'] == {'database': 'langchat', 'databaseHost': '127.0.0.1'}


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