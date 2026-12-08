"""Retention by manifest age: fake clock, dry-run, and non-tool directories are safe."""

import json

import pytest

from app.backup.manifest import KIND, write_manifest
from app.backup.retention import RetentionError, prune_backups

DAY_MS = 86_400_000
NOW = 2_000_000_000_000


def _backup(root, name: str, created_at: int, payload: bytes = b'ciphertext'):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / 'database.dump.enc').write_bytes(payload)
    write_manifest(directory, {
        'schemaVersion': 1,
        'kind': KIND,
        'createdAt': created_at,
        'createdAtIso': '2026-01-01T00:00:00Z',
        'alembicRevision': '0035_knowledge_hnsw_index',
        'artifacts': [],
    })
    return directory, payload


def test_expired_backups_are_removed_and_recent_ones_kept(tmp_path):
    old, old_payload = _backup(tmp_path, 'old', NOW - 2 * DAY_MS, b'old' * 7)
    recent, _ = _backup(tmp_path, 'recent', NOW - 60_000, b'new')

    result = prune_backups(tmp_path, 1, now_ms=NOW)

    assert not old.exists()
    assert recent.is_dir()
    actions = {entry.directory.name: entry.action for entry in result.entries}
    assert actions == {'old': 'removed', 'recent': 'kept'}
    assert result.freed_bytes == result.removed[0].bytes
    assert result.freed_bytes > len(old_payload)  # includes manifest.json


def test_dry_run_reports_without_deleting(tmp_path):
    old, old_payload = _backup(tmp_path, 'old', NOW - 3 * DAY_MS)
    recent, _ = _backup(tmp_path, 'recent', NOW - 1_000)

    result = prune_backups(tmp_path, 1, dry_run=True, now_ms=NOW)

    assert old.is_dir()
    assert recent.is_dir()
    assert [entry.directory.name for entry in result.would_remove] == ['old']
    assert result.freed_bytes == 0
    assert result.would_remove[0].bytes > len(old_payload)


def test_malformed_manifest_is_skipped_not_deleted(tmp_path):
    directory = tmp_path / 'broken'
    directory.mkdir()
    (directory / 'manifest.json').write_text('{not json', encoding='utf-8')
    valid, _ = _backup(tmp_path, 'valid-old', NOW - 5 * DAY_MS)

    result = prune_backups(tmp_path, 1, now_ms=NOW)

    assert directory.is_dir()
    assert not valid.exists()
    skipped = [entry for entry in result.entries if entry.action == 'skipped']
    assert [entry.directory.name for entry in skipped] == ['broken']
    assert 'manifest' in skipped[0].reason


def test_non_tool_directories_are_never_candidates(tmp_path):
    notes = tmp_path / 'operator-notes'
    notes.mkdir()
    (notes / 'manifest.json').write_text(json.dumps({'kind': 'not-ours'}), encoding='utf-8')
    plain = tmp_path / 'restored-copy'
    plain.mkdir()
    (plain / 'data.bin').write_bytes(b'x')

    result = prune_backups(tmp_path, 1, now_ms=NOW)

    assert notes.is_dir()
    assert plain.is_dir()
    assert [(entry.directory.name, entry.action) for entry in result.entries] == [
        ('operator-notes', 'skipped'),
    ]


def test_manifest_validation_still_lets_valid_ones_through(tmp_path):
    valid, _ = _backup(tmp_path, 'valid', NOW - 10)

    result = prune_backups(tmp_path, 30, now_ms=NOW)

    assert valid.is_dir()
    assert [entry.action for entry in result.entries] == ['kept']


@pytest.mark.parametrize('days', [0, -1])
def test_invalid_retention_days_is_rejected(tmp_path, days):
    with pytest.raises(RetentionError):
        prune_backups(tmp_path, days, now_ms=NOW)