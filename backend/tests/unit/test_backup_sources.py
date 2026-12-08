"""Backup sources: read-only host tar, pg_dump command shape, S3 inventory, secrets."""

import io
import json
import sys
import tarfile

import pytest

from app.backup import sources
from app.backup.sources import (
    BackupSourceError,
    FilePlan,
    StreamStats,
    files_tar_chunks,
    host_tar_chunks,
    pg_dump_chunks,
    project_files_volume,
    resolve_files_plan,
    s3_inventory_chunks,
    s3_tar_chunks,
)
from app.settings import Settings


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def test_host_tar_streams_regular_files_and_skips_directories(tmp_path):
    (tmp_path / 'a.txt').write_bytes(b'hello')
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub' / 'b.bin').write_bytes(b'0123456789')
    stats = StreamStats()

    archive = b''.join(host_tar_chunks(tmp_path, stats))

    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        members = {member.name: member for member in tar.getmembers() if member.isfile()}
        assert set(members) == {'a.txt', 'sub/b.bin'}
        assert tar.extractfile('a.txt').read() == b'hello'
        assert tar.extractfile('sub/b.bin').read() == b'0123456789'

    assert stats.files == 2
    assert stats.bytes == 15
    assert 'non-regular:sub' in stats.skipped


def test_host_tar_rejects_missing_root(tmp_path):
    with pytest.raises(BackupSourceError):
        list(host_tar_chunks(tmp_path / 'missing', StreamStats()))


def test_pg_dump_local_keeps_password_out_of_argv(monkeypatch):
    captured: dict = {}

    def fake(command, *, env=None, what, password=None):
        captured.update(command=command, env=env, what=what, password=password)
        yield b'dump-bytes'

    monkeypatch.setattr(sources, '_subprocess_chunks', fake)
    monkeypatch.setattr(
        sources.shutil, 'which', lambda name: '/usr/bin/pg_dump' if name == 'pg_dump' else None,
    )

    chunks = list(pg_dump_chunks('postgresql://alice:hunter2@db.internal:5433/appdb'))

    assert chunks == [b'dump-bytes']
    assert captured['env']['PGPASSWORD'] == 'hunter2'
    assert 'hunter2' not in ' '.join(captured['command'])
    assert '--format=custom' in captured['command']
    assert captured['command'][-2:] == ['--dbname', 'appdb']
    assert '--host' in captured['command']


def test_pg_dump_container_uses_docker_exec_and_env_password(monkeypatch):
    captured: dict = {}

    def fake(command, *, env=None, what, password=None):
        captured.update(command=command, env=env, what=what)
        yield b'x'

    monkeypatch.setattr(sources, '_subprocess_chunks', fake)
    monkeypatch.setattr(sources, 'docker_available', lambda: True)

    list(pg_dump_chunks('postgresql://alice:hunter2@db:5432/appdb', container='langchat-postgres-1'))

    assert captured['command'][:4] == ['docker', 'exec', '-i', '-e']
    assert 'langchat-postgres-1' in captured['command']
    assert captured['command'][-2:] == ['--dbname', 'appdb']
    assert captured['command'][captured['command'].index('--username') + 1] == 'alice'
    assert captured['env']['PGPASSWORD'] == 'hunter2'
    assert 'hunter2' not in ' '.join(captured['command'])


def test_pg_dump_requires_docker_or_host_binary(monkeypatch):
    monkeypatch.setattr(sources, 'docker_available', lambda: False)
    with pytest.raises(BackupSourceError):
        list(pg_dump_chunks('postgresql://u:p@db:5432/appdb', container='pg'))
    monkeypatch.setattr(sources.shutil, 'which', lambda name: None)
    with pytest.raises(BackupSourceError):
        list(pg_dump_chunks('postgresql://u:p@db:5432/appdb'))


def test_non_postgres_urls_are_rejected():
    with pytest.raises(BackupSourceError):
        list(pg_dump_chunks('sqlite+aiosqlite:///tmp/app.db'))
    with pytest.raises(BackupSourceError):
        list(pg_dump_chunks('postgresql://user@host:5432/'))


def test_subprocess_failure_scrubs_the_password_from_stderr():
    secret = 'hunter2-not-in-logs'
    code = (
        "import sys\n"
        "sys.stdout.buffer.write(b'partial')\n"
        f"sys.stderr.write('pg_dump: password={secret}')\n"
        "raise SystemExit(3)\n"
    )

    with pytest.raises(BackupSourceError) as error:
        list(sources._subprocess_chunks(
            [sys.executable, '-c', code], what='test pg_dump', password=secret,
        ))
    message = str(error.value)
    assert secret not in message
    assert '***' in message
    assert '退出码 3' in message


def test_resolve_files_plan_prefers_host_root_and_honours_none(tmp_path):
    settings = _settings(file_root=tmp_path)
    plan = resolve_files_plan(settings, 'auto')
    assert plan.kind == 'host'
    assert plan.target == str(tmp_path)
    assert resolve_files_plan(settings, 'none').kind == 'none'
    with pytest.raises(BackupSourceError):
        resolve_files_plan(settings, f'host:{tmp_path / "missing"}')
    with pytest.raises(BackupSourceError):
        resolve_files_plan(settings, 'bogus:thing')


def test_resolve_files_plan_s3_then_docker_volume_fallback(tmp_path, monkeypatch):
    assert resolve_files_plan(_settings(file_storage='S3'), 'auto').kind == 's3'

    settings = _settings(file_root=tmp_path / 'missing', backup_files_volume='custom_files')
    monkeypatch.setattr(sources, 'docker_available', lambda: True)
    monkeypatch.setattr(sources, '_run_capture', lambda *a, **k: (0, ''))
    plan = resolve_files_plan(settings, 'auto')
    assert plan.kind == 'docker'
    assert plan.target == 'custom_files'

    monkeypatch.setattr(sources, 'docker_available', lambda: False)
    assert resolve_files_plan(settings, 'auto').kind == 'none'


def test_project_files_volume_defaults_to_compose_project(tmp_path, monkeypatch):
    monkeypatch.setenv('COMPOSE_PROJECT_NAME', 'demo')
    assert project_files_volume(_settings()) == 'demo_files'
    assert project_files_volume(_settings(backup_files_volume='explicit')) == 'explicit'


def test_files_tar_chunks_rejects_unusable_plan():
    with pytest.raises(BackupSourceError):
        list(files_tar_chunks(FilePlan('none'), StreamStats()))


class _FakeStorage:
    def __init__(self, objects: dict[str, bytes]):
        self.objects = objects

    def list_keys(self):
        for key, body in self.objects.items():
            yield key, len(body)

    def iter_chunks(self, object_key: str):
        yield self.objects[object_key]


def test_s3_inventory_is_ndjson_of_relative_keys(monkeypatch):
    monkeypatch.setattr(
        sources, '_s3_storage',
        lambda settings: _FakeStorage({'a/x.png': b'abc', 'y.txt': b'12345'}),
    )
    stats = StreamStats()

    lines = [json.loads(line) for line in s3_inventory_chunks(_settings(), stats)]

    assert lines == [{'key': 'a/x.png', 'size': 3}, {'key': 'y.txt', 'size': 5}]
    assert stats.files == 2
    assert stats.bytes == 8


def test_s3_objects_tar_roundtrips_bytes(monkeypatch):
    monkeypatch.setattr(
        sources, '_s3_storage',
        lambda settings: _FakeStorage({'a/x.png': b'abc', 'y.txt': b'12345'}),
    )
    stats = StreamStats()

    archive = b''.join(s3_tar_chunks(_settings(), stats))

    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as tar:
        assert tar.extractfile('a/x.png').read() == b'abc'
        assert tar.extractfile('y.txt').read() == b'12345'
    assert stats.files == 2
    assert stats.bytes == 8