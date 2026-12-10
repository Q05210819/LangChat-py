"""Restore-drill helpers: scratch names, hashing reader, manifest decryption, smoke, reports."""

import hashlib
import io
import json
import re
import tarfile

import pytest

from app.backup import drill
from app.backup.crypto import (
    ENCRYPTOR_AES,
    BackupCryptoError,
    EncryptorSpec,
    encrypt_stream,
    key_fingerprint,
)
from app.backup.drill import (
    DrillError,
    DrillOptions,
    _check_credential,
    _check_file,
    _check_session,
    _decryptor,
    _HashingReader,
    _member_matches,
    _scratch_name,
    run_drill,
)
from app.backup.manifest import build_manifest, now_ms, write_manifest
from app.settings import Settings

KEY_HEX = '11' * 32
KEY_BYTES = bytes.fromhex(KEY_HEX)


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def _spec() -> EncryptorSpec:
    return EncryptorSpec(ENCRYPTOR_AES, key=KEY_BYTES)


def test_scratch_name_is_a_safe_postgres_identifier():
    name = _scratch_name('langnexa_restore_drill_')

    assert name == name.lower()
    assert re.fullmatch(r'[a-z_][a-z0-9_]*', name)
    assert len(name) <= 60
    assert name.startswith('langnexa_restore_drill_')
    assert _scratch_name('langnexa_restore_drill_') != name


def test_scratch_name_sanitizes_hostile_prefixes():
    name = _scratch_name('1Bad-Prefix.$(rm) ')
    assert name == name.lower()
    assert name[0] not in '0123456789'
    assert re.fullmatch(r'[a-z_][a-z0-9_]*', name)


def test_hashing_reader_hashes_exactly_the_bytes_it_releases():
    reader = _HashingReader(iter([b'abc', b'', b'defg']))

    assert reader.read(2) == b'ab'
    assert reader.read(100) == b'cdefg'
    assert reader.read(10) == b''
    assert reader.size == 7
    assert reader.sha256 == hashlib.sha256(b'abcdefg').hexdigest()


def test_hashing_reader_drain_reads_everything():
    reader = _HashingReader(iter([b'x' * 3, b'y' * 2]))
    reader.drain()
    assert reader.size == 5
    assert reader.sha256 == hashlib.sha256(b'xxxyy').hexdigest()


def test_member_matches_strips_archive_prefixes():
    assert _member_matches('./media/a.png', 'media/a.png')
    assert _member_matches('/media/a.png', 'media/a.png')
    assert not _member_matches('media/other.png', 'media/a.png')


def test_decryptor_builds_aes_and_rejects_unknown(monkeypatch):
    settings = _settings(backup_encryption_key=KEY_HEX)
    spec = _decryptor({'encryptor': ENCRYPTOR_AES}, settings)
    assert spec.kind == ENCRYPTOR_AES
    assert spec.key == KEY_BYTES

    with pytest.raises(DrillError):
        _decryptor({'encryptor': 'nonsense'}, settings)


def test_decryptor_rejects_a_manifest_from_a_different_backup_key():
    settings = _settings(backup_encryption_key=KEY_HEX)
    other = EncryptorSpec(ENCRYPTOR_AES, key=b'\x22' * 32)
    manifest = {
        'encryptor': ENCRYPTOR_AES,
        'backupKey': {'fingerprint': key_fingerprint(other)},
    }

    with pytest.raises(BackupCryptoError, match='指纹'):
        _decryptor(manifest, settings)


def _write_manifest(directory, *, created_at: int, fingerprint: str = '') -> None:
    directory.mkdir()
    write_manifest(directory, build_manifest(
        created_at=created_at,
        code_head='head',
        database_revision='head',
        encryptor=ENCRYPTOR_AES,
        database='app',
        database_host='db',
        encryption_active_version='v1',
        retention_days=7,
        artifacts=[],
        skipped=[],
        backup_key_fingerprint=fingerprint,
    ))


def test_drill_rejects_a_stale_backup_before_creating_scratch(tmp_path):
    backup = tmp_path / 'stale'
    _write_manifest(backup, created_at=now_ms() - 49 * 3_600_000)
    options = DrillOptions(
        url='postgresql://u:pw@127.0.0.1:1/prod',
        backup_dir=backup,
        backup_root=tmp_path / 'root',
    )

    report = run_drill(options, _settings())

    assert report['status'] == 'FAIL'
    assert '过期' in report['error']
    assert report['scratch']['created'] is False


def test_drill_accepts_a_stale_backup_only_with_allow_stale(tmp_path):
    backup = tmp_path / 'stale'
    _write_manifest(backup, created_at=now_ms() - 49 * 3_600_000)
    options = DrillOptions(
        url='postgresql://u:pw@127.0.0.1:1/prod',
        backup_dir=backup,
        backup_root=tmp_path / 'root',
        allow_stale=True,
    )

    report = run_drill(options, _settings())

    # It gets past the freshness gate and fails later on the unreachable database.
    assert '过期' not in (report['error'] or '')
    assert report['scratch']['created'] is False


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetch(self, sql: str):
        return self.rows


def test_empty_deployments_fail_by_default():
    empty = _Rows([])
    assert _check_session(empty).status == 'FAIL'
    assert _check_credential(empty, _settings()).status == 'FAIL'


def test_empty_deployments_pass_only_with_explicit_allow_empty():
    empty = _Rows([])
    assert _check_session(empty, allow_empty=True).status == 'PASS'
    assert _check_credential(empty, _settings(), allow_empty=True).status == 'PASS'


def test_file_check_matches_the_object_inside_the_encrypted_tar(tmp_path):
    payload = b'image-bytes'
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w|gz') as tar:
        info = tarfile.TarInfo('media/a.png')
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    archive = tmp_path / 'files.tar.gz.enc'
    encrypt_stream(iter([raw.getvalue()]), archive, _spec())

    entry = {'name': 'files.tar.gz.enc'}
    target = _Rows([('media/a.png', len(payload), hashlib.sha256(payload).hexdigest())])
    check = _check_file(target, _settings(), entry, tmp_path, _spec())
    assert check.status == 'PASS', check.detail

    corrupted = _Rows([('media/a.png', len(payload), '0' * 64)])
    assert _check_file(corrupted, _settings(), entry, tmp_path, _spec()).status == 'FAIL'


def test_file_check_fails_when_backup_has_no_files_artifact(tmp_path):
    target = _Rows([('media/a.png', 3, 'a' * 64)])
    check = _check_file(target, _settings(), None, tmp_path, _spec())
    assert check.status == 'FAIL'
    assert '没有文件产物' in check.detail


def test_drill_refuses_scratch_name_colliding_with_source_database(tmp_path, monkeypatch):
    monkeypatch.setattr(drill, '_scratch_name', lambda prefix: 'prod')
    options = DrillOptions(
        url='postgresql://u:supersecret@127.0.0.1:1/prod',
        backup_dir=tmp_path / 'backup',
        backup_root=tmp_path / 'root',
    )

    report = run_drill(options, _settings())

    assert report['status'] == 'FAIL'
    assert '冲突' in report['error']
    assert 'supersecret' not in json.dumps(report, ensure_ascii=False)
    assert report['scratch']['created'] is False
    assert report['scratch']['dropped'] is False
    assert tmp_path.joinpath('root', 'drill-reports').is_dir()
    assert report['reportPath'].endswith('.json')
    assert tmp_path.joinpath(report['reportPath']).is_file()


def test_drill_fails_closed_when_backup_manifest_is_missing(tmp_path):
    backup = tmp_path / 'not-a-backup'
    backup.mkdir()
    options = DrillOptions(
        url='postgresql://u:supersecret@127.0.0.1:1/prod',
        backup_dir=backup,
        backup_root=tmp_path / 'root',
    )

    report = run_drill(options, _settings())

    assert report['status'] == 'FAIL'
    assert 'manifest' in report['error']
    assert report['scratch']['created'] is False
    assert tmp_path.joinpath(report['reportPath']).is_file()
    log_path = tmp_path.joinpath(report['reportPath']).with_suffix('.log')
    assert log_path.is_file()
    assert 'drill FAIL' in log_path.read_text(encoding='utf-8')

def test_container_client_uses_a_real_tab_separator(monkeypatch):
    captured: dict = {}

    def fake_run(command, *, env=None, what, password=None):
        captured['command'] = command
        return 0, 'a\tb\nc\td'

    monkeypatch.setattr(drill, '_run_capture', fake_run)
    from sqlalchemy.engine import make_url

    client = drill._ContainerClient(make_url('postgresql://alice:pw@db:5432/app'), 'pg', 'scratch')
    assert client.fetch('SELECT 1, 2') == [('a', 'b'), ('c', 'd')]
    separator = captured['command'][captured['command'].index('-F') + 1]
    assert separator == '\t'
    assert '\\t' not in captured['command']


def test_container_restore_passes_the_database_username(monkeypatch):
    monkeypatch.setattr(drill, 'docker_available', lambda: True)
    from sqlalchemy.engine import make_url

    command, _ = drill._restore_command(
        make_url('postgresql://alice:pw@db:5432/app'), 'scratch', 'pg-container',
    )
    assert command[command.index('--username') + 1] == 'alice'
    assert command[command.index('--dbname') + 1] == 'scratch'
