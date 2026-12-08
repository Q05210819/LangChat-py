"""Read-only sources for a deployment backup.

Three source families, each streamed so nothing is ever materialised as plaintext on disk:

* PostgreSQL — ``pg_dump --format=custom`` either from a host binary or through
  ``docker exec`` into the database container (production runs PostgreSQL in Compose, so
  the DB client usually exists only inside it).
* File volume — a tar.gz of the configured ``LANGCHAT_FILE_ROOT`` when it is readable
  from the runner, or of the Docker volume (mounted read-only inside a throwaway
  ``alpine`` container) when it is not.
* S3 — when ``LANGCHAT_FILE_STORAGE=S3`` the object bytes are streamed into a tar and an
  NDJSON inventory is emitted beside them.

Passwords are passed to child processes through the environment, never on a command line,
and any captured stderr is scrubbed of the password before it can reach a log or a
terminal. The database URL is never rendered with its password.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tarfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.settings import Settings

_READ_CHUNK = 1 << 20
_TERM_TIMEOUT = 60


class BackupSourceError(RuntimeError):
    """A configured source could not be read; the run must not look successful."""


@dataclass
class StreamStats:
    files: int = 0
    bytes: int = 0
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {'files': self.files, 'bytes': self.bytes, 'skipped': self.skipped}


@dataclass(frozen=True)
class FilePlan:
    kind: str  # host | docker | s3 | none
    target: str = ''
    reason: str = ''

    def describe(self) -> dict:
        payload = {'kind': self.kind}
        if self.target:
            payload['target'] = self.target
        if self.reason:
            payload['reason'] = self.reason
        return payload


# -- child process plumbing ----------------------------------------------------------


def _sanitize(text: str, secret: str | None) -> str:
    if secret:
        text = text.replace(secret, '***')
    return text.strip()


def _drain(readable) -> bytes:
    return readable.read() if readable is not None else b''


def _subprocess_chunks(
    command: list[str],
    *,
    env: dict[str, str] | None = None,
    what: str,
    password: str | None = None,
) -> Iterator[bytes]:
    try:
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except OSError as exc:
        raise BackupSourceError(f'{what} 无法启动：{type(exc).__name__}') from exc
    assert process.stdout is not None
    # Drain stderr on a thread: a chatty child must not fill the pipe and deadlock while
    # we are still reading stdout.
    stderr_parts: list[bytes] = []

    def drain() -> None:
        stderr_parts.append(_drain(process.stderr))

    stderr_thread = threading.Thread(target=drain, name=f'{what}-stderr', daemon=True)
    stderr_thread.start()
    failure: BaseException | None = None
    try:
        while True:
            chunk = process.stdout.read(_READ_CHUNK)
            if not chunk:
                break
            yield chunk
    except BaseException as exc:  # consumer aborted; make the producer exit
        failure = exc
        process.kill()
        raise
    finally:
        if process.poll() is None:
            process.wait(timeout=_TERM_TIMEOUT)
        stderr_thread.join(timeout=10)
    stderr = _sanitize(b''.join(stderr_parts).decode('utf-8', 'replace'), password)
    if failure is None and process.returncode != 0:
        raise BackupSourceError(
            f'{what} 失败（退出码 {process.returncode}）：{stderr[-2000:]}',
        )


def _run_capture(
    command: list[str], *, env: dict[str, str] | None = None, what: str,
    password: str | None = None,
) -> tuple[int, str]:
    try:
        result = subprocess.run(
            command, capture_output=True, env=env, text=True,
            encoding='utf-8', errors='replace', timeout=120,
        )
    except OSError as exc:
        raise BackupSourceError(f'{what} 无法启动：{type(exc).__name__}') from exc
    output = (result.stdout + result.stderr).strip()
    return result.returncode, _sanitize(output, password)


def docker_available() -> bool:
    return shutil.which('docker') is not None


def _docker_env(url) -> dict[str, str]:
    env = dict(os.environ)
    if url.password:
        env['PGPASSWORD'] = url.password
    return env


# -- PostgreSQL ----------------------------------------------------------------------


def _postgres_url(url: str):
    parsed = make_url(url)
    if not parsed.drivername.startswith('postgresql'):
        raise BackupSourceError('部署备份只支持 PostgreSQL（需要 pg_dump）')
    if not parsed.database:
        raise BackupSourceError('数据库 URL 未指定数据库名')
    return parsed


def pg_dump_chunks(
    url: str, *, container: str = '',
) -> Iterator[bytes]:
    """Stream a custom-format dump of the whole database."""
    parsed = _postgres_url(url)
    password = parsed.password
    env = _docker_env(parsed)
    dump_args = [
        '--format=custom',
        '--no-owner',
        '--no-privileges',
        '--dbname', parsed.database,
    ]
    if container:
        if not docker_available():
            raise BackupSourceError('配置了 --pg-container 但 docker 不可用')
        command = [
            'docker', 'exec', '-i', '-e', 'PGPASSWORD', container, 'pg_dump',
            '--username', parsed.username or 'postgres', *dump_args,
        ]
        what = f'docker exec {container} pg_dump'
    else:
        binary = shutil.which('pg_dump')
        if binary is None:
            raise BackupSourceError(
                'pg_dump 不在 PATH；在生产 Compose 中用 --pg-container 或安装 PostgreSQL 客户端',
            )
        command = [
            binary,
            '--host', parsed.host or '127.0.0.1',
            '--port', str(parsed.port or 5432),
            '--username', parsed.username or 'postgres',
            *dump_args,
        ]
        what = 'pg_dump'
    yield from _subprocess_chunks(command, env=env, what=what, password=password)


def database_revision(url: str, *, container: str = '') -> tuple[str | None, str]:
    """Return the source database's Alembic revision, or ``(None, reason)``.

    A failure here does not abort the backup: the manifest records the missing value and
    the reason, and the restore drill then compares against ``alembicRevision`` (code
    head) instead of a database value.
    """
    parsed = _postgres_url(url)
    password = parsed.password
    if container:
        env = _docker_env(parsed)
        command = [
            'docker', 'exec', '-e', 'PGPASSWORD', container, 'psql',
            '-U', parsed.username or 'postgres', '-d', parsed.database,
            '-tAc', 'SELECT version_num FROM alembic_version',
        ]
        code, output = _run_capture(
            command, env=env, what=f'docker exec {container} psql', password=password,
        )
        if code == 0 and output:
            return output.splitlines()[0].strip(), ''
        return None, f'无法读取数据库 revision（退出码 {code}）'
    try:
        with psycopg.connect(
            host=parsed.host or '127.0.0.1',
            port=parsed.port or 5432,
            user=parsed.username,
            password=parsed.password,
            dbname=parsed.database,
            autocommit=True,
            connect_timeout=10,
        ) as connection:
            row = connection.execute('SELECT version_num FROM alembic_version').fetchone()
        if row is None:
            return None, 'alembic_version 表为空'
        return str(row[0]), ''
    except Exception as exc:  # connection refused / auth / missing table
        return None, f'无法连接源数据库读取 revision：{type(exc).__name__}'


# -- file volumes --------------------------------------------------------------------


def _stream_from_writer(
    what: str, body: Callable[[object], None],
) -> Iterator[bytes]:
    """Run ``body(write_handle)`` on a thread and yield the bytes it writes."""
    read_fd, write_fd = os.pipe()
    failure: list[BaseException] = []

    def worker() -> None:
        try:
            with os.fdopen(write_fd, 'wb', buffering=_READ_CHUNK) as handle:
                body(handle)
        except BaseException as exc:  # surfaced by the consumer below
            failure.append(exc)

    thread = threading.Thread(target=worker, name=f'backup-{what}', daemon=True)
    thread.start()
    try:
        with os.fdopen(read_fd, 'rb') as source:
            while True:
                data = source.read(_READ_CHUNK)
                if not data:
                    break
                yield data
    finally:
        thread.join(timeout=_TERM_TIMEOUT)
    if failure:
        raise BackupSourceError(f'{what} 生成归档失败：{type(failure[0]).__name__}') from failure[0]


class _ChunkReader:
    """File-like adapter so ``tarfile.addfile`` can stream an object without buffering it."""

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = iter(chunks)
        self._buffer = b''
        self._done = False

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            parts = [self._buffer]
            self._buffer = b''
            parts.extend(self._chunks)
            self._done = True
            return b''.join(parts)
        while len(self._buffer) < size and not self._done:
            try:
                self._buffer += next(self._chunks)
            except StopIteration:
                self._done = True
        out, self._buffer = self._buffer[:size], self._buffer[size:]
        return out


def _add_path(tar: tarfile.TarFile, root: Path, path: Path, stats: StreamStats) -> None:
    relative = path.relative_to(root).as_posix()
    if path.is_symlink():
        stats.skipped.append(f'symlink:{relative}')
        return
    if not path.is_file():
        stats.skipped.append(f'non-regular:{relative}')
        return
    info = tar.gettarinfo(str(path), arcname=relative)
    info.uid = 0
    info.gid = 0
    info.uname = ''
    info.gname = ''
    stats.files += 1
    stats.bytes += max(info.size, 0)
    with path.open('rb') as handle:
        tar.addfile(info, handle)


def host_tar_chunks(root: Path, stats: StreamStats) -> Iterator[bytes]:
    if not root.is_dir():
        raise BackupSourceError(f'文件根目录不存在或不可读：{root}')

    def body(raw) -> None:
        with tarfile.open(fileobj=raw, mode='w|gz', format=tarfile.PAX_FORMAT) as tar:
            for path in sorted(root.rglob('*')):
                _add_path(tar, root, path, stats)

    yield from _stream_from_writer('files tar', body)


def docker_tar_chunks(volume: str, stats: StreamStats) -> Iterator[bytes]:
    if not docker_available():
        raise BackupSourceError('文件卷备份需要 docker，但 docker 不可用')
    code, _ = _run_capture(
        ['docker', 'volume', 'inspect', volume], what=f'docker volume inspect {volume}',
    )
    if code != 0:
        raise BackupSourceError(f'Docker 卷不存在或不可读：{volume}')
    command = [
        'docker', 'run', '--rm', '--network', 'none',
        '-v', f'{volume}:/data:ro', 'alpine:3.20',
        'tar', '-czf', '-', '--numeric-owner', '-C', '/data', '.',
    ]
    # The alpine tar path writes an archive only; the volume is mounted read-only.
    # Counts cannot be known without a second pass, so the manifest records the archive
    # digest and the command's own file list is not required.
    stats.skipped.append('files-count-unavailable-docker-volume')
    yield from _subprocess_chunks(command, what=f'docker tar {volume}')


def project_files_volume(settings: Settings) -> str:
    explicit = (getattr(settings, 'backup_files_volume', '') or '').strip()
    if explicit:
        return explicit
    project = (os.environ.get('COMPOSE_PROJECT_NAME') or 'langchat').strip()
    return f'{project}_files'


def resolve_files_plan(settings: Settings, requested: str) -> FilePlan:
    """Decide where file bytes come from. ``auto`` prefers a host-readable root."""
    requested = (requested or 'auto').strip()
    if requested.lower() == 'none':
        return FilePlan('none', reason='operator disabled the file volume')
    if requested.lower() != 'auto':
        kind, _, target = requested.partition(':')
        kind = kind.lower()
        if kind == 'host':
            root = Path(target).expanduser()
            if not root.is_dir():
                raise BackupSourceError(f'指定的文件根目录不存在：{root}')
            return FilePlan('host', target=str(root))
        if kind == 'docker':
            if not target:
                target = project_files_volume(settings)
            return FilePlan('docker', target=target)
        raise BackupSourceError(f'无法识别的 --files-source：{requested}（用 auto|none|host:路径|docker:卷名）')

    if (settings.file_storage or 'LOCAL').strip().upper() == 'S3':
        return FilePlan('s3', reason='LANGCHAT_FILE_STORAGE=S3')
    root = Path(settings.file_root).expanduser()
    if root.is_dir():
        return FilePlan('host', target=str(root))
    volume = project_files_volume(settings)
    if docker_available():
        code, _ = _run_capture(
            ['docker', 'volume', 'inspect', volume], what='docker volume inspect',
        )
        if code == 0:
            return FilePlan('docker', target=volume)
    return FilePlan('none', reason='文件根目录不存在，且未找到对应的 Docker 卷')


def files_tar_chunks(plan: FilePlan, stats: StreamStats) -> Iterator[bytes]:
    if plan.kind == 'host':
        yield from host_tar_chunks(Path(plan.target), stats)
        return
    if plan.kind == 'docker':
        yield from docker_tar_chunks(plan.target, stats)
        return
    raise BackupSourceError(f'文件来源不可用：{plan.kind}')


# -- S3 ------------------------------------------------------------------------------


def s3_configured(settings: Settings) -> bool:
    return (settings.file_storage or 'LOCAL').strip().upper() == 'S3'


def _s3_storage(settings: Settings):
    from app.files.factory import create_storage

    storage = create_storage(settings)
    if getattr(storage, 'platform', '') != 'S3':
        raise BackupSourceError('当前文件存储不是 S3，无法导出 S3 对象')
    return storage


def s3_inventory_chunks(settings: Settings, stats: StreamStats) -> Iterator[bytes]:
    storage = _s3_storage(settings)
    for key, size in storage.list_keys():
        stats.files += 1
        stats.bytes += int(size)
        yield (json.dumps({'key': key, 'size': int(size)}, ensure_ascii=False,
                          sort_keys=True) + '\n').encode('utf-8')


def s3_tar_chunks(settings: Settings, stats: StreamStats) -> Iterator[bytes]:
    storage = _s3_storage(settings)
    keys = [(key, int(size)) for key, size in storage.list_keys()]
    if not keys:
        # Still emit a valid empty gzip tar so the artifact exists and verifies.
        pass

    def body(raw) -> None:
        with tarfile.open(fileobj=raw, mode='w|gz', format=tarfile.PAX_FORMAT) as tar:
            for key, size in keys:
                info = tarfile.TarInfo(name=key)
                info.size = size
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ''
                info.gname = ''
                stats.files += 1
                stats.bytes += size
                tar.addfile(info, _ChunkReader(storage.iter_chunks(key)))

    yield from _stream_from_writer('s3 objects tar', body)


__all__ = [
    'BackupSourceError',
    'FilePlan',
    'StreamStats',
    'database_revision',
    'docker_available',
    'docker_tar_chunks',
    'files_tar_chunks',
    'host_tar_chunks',
    'pg_dump_chunks',
    'project_files_volume',
    'resolve_files_plan',
    's3_configured',
    's3_inventory_chunks',
    's3_tar_chunks',
]