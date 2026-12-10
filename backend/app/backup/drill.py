"""Automated restore drill: restore the latest encrypted backup into a scratch database.

Safety rails, in order of importance:

1. The scratch database name is generated locally (``LANGNEXA_BACKUP_SCRATCH_PREFIX`` +
   UTC stamp + random suffix) and validated against ``[a-z0-9_]``. It is compared against
   the live source database name and the database named in ``LANGNEXA_DATABASE_URL``
   before anything is created, and creation aborts if it already exists.
2. The backup's payload is decrypted in memory and streamed straight into
   ``pg_restore``; no plaintext dump ever lands on disk.
3. The scratch database is dropped in a ``finally`` block unless ``--keep`` is given, so
   a failed drill does not leave a second copy of production data behind.
4. The report written to ``<backup_root>/drill-reports/`` contains names, digests and
   statuses only — never a credential, ciphertext or connection string.

Smoke checks read the *restored* database: a session joins its user/account, a stored
file row is matched against the bytes inside the files tar and SHA-256 compared, and a
credential row is decrypted with the deployment master key. Empty data (no session,
credential or file rows) is a **failure** by default: an empty backup must never produce a
green drill. ``--allow-empty`` is the explicit opt-in for a genuinely empty deployment;
``--strict`` still fails empty checks even with that flag.

The backup must also be fresh: ``LANGNEXA_BACKUP_MAX_AGE_HOURS`` (default 48) bounds its
age, and ``--allow-stale`` is the explicit opt-in for older input.

The module is operator tooling, not API code: it is imported by ``app.backup.cli`` only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

from app.auth.credentials import CredentialService, EncryptedSecret
from app.backup.alerts import run_alert
from app.backup.crypto import (
    ENCRYPTOR_AES,
    ENCRYPTOR_AGE,
    BackupCryptoError,
    EncryptorSpec,
    decrypt_stream,
    parse_key,
    require_matching_key,
)
from app.backup.manifest import (
    BackupManifestError,
    manifest_backup_key_fingerprint,
    read_manifest,
    reject_stale,
    utc_iso,
)
from app.backup.sources import _run_capture, _sanitize, docker_available
from app.settings import Settings

logger = logging.getLogger('app.backup.drill')

DRILL_KIND = 'restore-drill'
REPORT_SCHEMA_VERSION = 1
_IDENTIFIER = re.compile(r'[^a-z0-9_]')


class DrillError(RuntimeError):
    """The drill could not run or the restored database failed a required check."""


@dataclass(frozen=True)
class DrillOptions:
    url: str
    backup_dir: Path
    backup_root: Path
    scratch_prefix: str = 'langnexa_restore_drill_'
    pg_container: str = ''
    keep: bool = False
    strict: bool = False
    allow_empty: bool = False
    max_age_hours: float | None = None
    allow_stale: bool = False
    alert_command: str = ''


@dataclass
class Check:
    name: str
    status: str  # PASS | FAIL | skipped
    detail: str = ''

    def as_dict(self) -> dict:
        return {'name': self.name, 'status': self.status, 'detail': self.detail}


# -- SQL -----------------------------------------------------------------------------


class _PsycopgClient:
    def __init__(self, parsed, database: str) -> None:
        self._parsed = parsed
        self._database = database

    def _connect(self):
        return psycopg.connect(
            host=self._parsed.host or '127.0.0.1',
            port=self._parsed.port or 5432,
            user=self._parsed.username,
            password=self._parsed.password,
            dbname=self._database,
            autocommit=True,
            connect_timeout=15,
        )

    def fetch(self, sql: str) -> list[tuple]:
        try:
            with self._connect() as connection:
                return list(connection.execute(sql).fetchall())
        except Exception as exc:
            raise DrillError(
                _sanitize(f'SQL 执行失败：{type(exc).__name__}', self._parsed.password),
            ) from exc

    def execute(self, sql: str) -> None:
        try:
            with self._connect() as connection:
                connection.execute(sql)
        except Exception as exc:
            raise DrillError(
                _sanitize(f'SQL 执行失败：{type(exc).__name__}', self._parsed.password),
            ) from exc

    def scalar(self, sql: str):
        rows = self.fetch(sql)
        if not rows:
            return None
        return rows[0][0]


class _ContainerClient:
    def __init__(self, parsed, container: str, database: str) -> None:
        self._parsed = parsed
        self._container = container
        self._database = database

    def _run(self, sql: str) -> tuple[int, str]:
        command = [
            'docker', 'exec', '-e', 'PGPASSWORD', self._container, 'psql',
            '-U', self._parsed.username or 'postgres',
            '-d', self._database,
            '-tA', '-F', '\t', '-v', 'ON_ERROR_STOP=1', '-c', sql,
        ]
        return _run_capture(
            command, env=_child_env(self._parsed), what=f'psql in {self._container}',
            password=self._parsed.password,
        )

    def fetch(self, sql: str) -> list[tuple]:
        code, output = self._run(sql)
        if code != 0:
            raise DrillError(f'psql 执行失败（退出码 {code}）：{output[-1000:]}')
        if not output.strip():
            return []
        return [tuple(line.split('\t')) for line in output.splitlines()]

    def execute(self, sql: str) -> None:
        code, output = self._run(sql)
        if code != 0:
            raise DrillError(f'psql 执行失败（退出码 {code}）：{output[-1000:]}')

    def scalar(self, sql: str):
        rows = self.fetch(sql)
        if not rows or not rows[0]:
            return None
        return rows[0][0]


def _child_env(parsed) -> dict[str, str]:
    import os

    env = dict(os.environ)
    if parsed.password:
        env['PGPASSWORD'] = parsed.password
    return env


def _clients(parsed, *, container: str, database: str):
    if container:
        return _ContainerClient(parsed, container, database)
    return _PsycopgClient(parsed, database)


# -- streaming helpers ---------------------------------------------------------------


class _HashingReader:
    """File-like wrapper that hashes bytes as the tar reader consumes them."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = iter(chunks)
        self._buffer = b''
        self._done = False
        self._digest = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            parts = [self._buffer]
            self.size += len(self._buffer)
            self._digest.update(self._buffer)
            self._buffer = b''
            for chunk in self._chunks:
                parts.append(chunk)
                self.size += len(chunk)
                self._digest.update(chunk)
            self._done = True
            return b''.join(parts)
        while len(self._buffer) < size and not self._done:
            try:
                self._buffer += next(self._chunks)
            except StopIteration:
                self._done = True
        out, self._buffer = self._buffer[:size], self._buffer[size:]
        self.size += len(out)
        self._digest.update(out)
        return out

    def drain(self) -> None:
        while self.read(1 << 20):
            pass

    @property
    def sha256(self) -> str:
        return self._digest.hexdigest()


def _stream_to_restore(
    command: list[str], chunks: Iterable[bytes], *, env: dict[str, str],
    password: str | None, what: str,
) -> tuple[int, str, int, str]:
    """Write decrypted chunks to a child's stdin; return (rc, stderr, size, sha256)."""
    digest = hashlib.sha256()
    size = 0
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE, env=env,
        )
    except OSError as exc:
        raise DrillError(f'{what} 无法启动：{type(exc).__name__}') from exc
    assert process.stdin is not None and process.stderr is not None
    stderr_parts: list[bytes] = []

    def drain() -> None:
        stderr_parts.append(process.stderr.read())

    thread = threading.Thread(target=drain, name=f'{what}-stderr', daemon=True)
    thread.start()
    try:
        for chunk in chunks:
            if not chunk:
                continue
            size += len(chunk)
            digest.update(chunk)
            process.stdin.write(chunk)
        process.stdin.close()
        process.wait(timeout=7200)
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        thread.join(timeout=30)
    stderr = _sanitize(b''.join(stderr_parts).decode('utf-8', 'replace'), password)
    return process.returncode, stderr, size, digest.hexdigest()


# -- drill steps ---------------------------------------------------------------------


def _decryptor(manifest: dict, settings: Settings) -> EncryptorSpec:
    encryptor = str(manifest.get('encryptor') or '')
    if encryptor == ENCRYPTOR_AES:
        spec = EncryptorSpec(ENCRYPTOR_AES, key=parse_key(settings.backup_encryption_key))
    elif encryptor == ENCRYPTOR_AGE:
        spec = EncryptorSpec(
            ENCRYPTOR_AGE,
            age_identity=(settings.backup_age_identity or ''),
        )
    else:
        raise DrillError(f'manifest 的加密方式不受支持：{encryptor or "（空）"}')
    require_matching_key(manifest_backup_key_fingerprint(manifest), spec)
    return spec


def _artifact(manifest: dict, kind: str) -> dict | None:
    for entry in manifest.get('artifacts') or []:
        if entry.get('kind') == kind:
            return entry
    return None


def _scratch_name(prefix: str) -> str:
    stamp = datetime.now(UTC).strftime('%Y%m%d%H%M%S')
    token = secrets.token_hex(3)
    name = _IDENTIFIER.sub('_', f'{prefix}{stamp}_{token}'.lower())
    if not name or name[0].isdigit():
        name = f'drill_{name}'
    return name[:60]


def _restore_command(parsed, scratch: str, container: str) -> tuple[list[str], str]:
    args = ['--dbname', scratch, '--no-owner', '--no-privileges']
    if container:
        if not docker_available():
            raise DrillError('配置了 --pg-container 但 docker 不可用')
        command = [
            'docker', 'exec', '-i', '-e', 'PGPASSWORD', container, 'pg_restore',
            '--username', parsed.username or 'postgres', *args,
        ]
        return command, f'docker exec {container} pg_restore'
    binary = shutil.which('pg_restore')
    if binary is None:
        raise DrillError(
            'pg_restore 不在 PATH；用 --pg-container 在数据库容器内恢复，或安装 PostgreSQL 客户端',
        )
    command = [
        binary,
        '--host', parsed.host or '127.0.0.1',
        '--port', str(parsed.port or 5432),
        '--username', parsed.username or 'postgres',
        *args,
    ]
    return command, 'pg_restore'


def _empty_check(name: str, detail: str, allow_empty: bool) -> Check:
    if allow_empty:
        return Check(name, 'PASS', f'{detail}（--allow-empty）')
    return Check(name, 'FAIL', f'{detail}；如确属空部署请显式加 --allow-empty')


def _check_session(target, *, allow_empty: bool = False) -> Check:
    try:
        rows = target.fetch(
            'SELECT s.id, s.account_id, u.username FROM sessions s '
            'JOIN users u ON u.id = s.user_id '
            'JOIN accounts a ON a.id = s.account_id LIMIT 1',
        )
    except DrillError as exc:
        return Check('session-read', 'FAIL', str(exc))
    if not rows:
        return _empty_check('session-read', '空部署：没有会话行（schema 与关联可用）', allow_empty)
    return Check('session-read', 'PASS', f'读取到会话 {rows[0][0]}（用户 {rows[0][2]}）')


def _check_credential(target, settings: Settings, *, allow_empty: bool = False) -> Check:
    try:
        rows = target.fetch(
            'SELECT id, purpose, ciphertext, key_version FROM credentials LIMIT 1',
        )
    except DrillError as exc:
        return Check('credential-decrypt', 'FAIL', str(exc))
    if not rows:
        return _empty_check('credential-decrypt', '空部署：没有凭据行', allow_empty)
    credential_id, purpose, ciphertext, key_version = rows[0]
    try:
        service = CredentialService(settings)
        plaintext = service.decrypt(EncryptedSecret(ciphertext, key_version))
    except ValueError as exc:
        return Check('credential-decrypt', 'FAIL', f'{exc}（凭据 {credential_id}）')
    if not plaintext:
        return Check('credential-decrypt', 'FAIL', f'凭据 {credential_id} 解密为空')
    return Check(
        'credential-decrypt', 'PASS',
        f'凭据 {credential_id}（用途 {purpose}）解密成功，{len(plaintext)} 字符',
    )


def _member_matches(name: str, object_key: str) -> bool:
    normalized = name.lstrip('./').lstrip('/')
    return normalized == object_key.lstrip('/')


def _check_file(
    target, settings: Settings, files_entry: dict | None, backup_dir: Path,
    spec: EncryptorSpec, *, allow_empty: bool = False,
) -> Check:
    try:
        rows = target.fetch(
            'SELECT object_key, size, sha256 FROM aigc_oss '
            'WHERE revoked_at IS NULL ORDER BY create_time LIMIT 1',
        )
    except DrillError as exc:
        return Check('file-download', 'FAIL', str(exc))
    if not rows:
        return _empty_check('file-download', '空部署：没有文件行', allow_empty)
    object_key, expected_size, expected_sha = rows[0]
    if files_entry is None:
        return Check('file-download', 'FAIL', f'数据库有文件 {object_key}，但备份没有文件产物')
    path = backup_dir / files_entry['name']
    reader = _HashingReader(decrypt_stream(path, spec))
    found = False
    actual_size = 0
    actual_sha = ''
    try:
        with tarfile.open(fileobj=reader, mode='r|gz') as tar:
            for member in tar:
                if not member.isfile() or not _member_matches(member.name, object_key):
                    continue
                found = True
                handle = tar.extractfile(member)
                digest = hashlib.sha256()
                assert handle is not None
                while True:
                    chunk = handle.read(1 << 20)
                    if not chunk:
                        break
                    actual_size += len(chunk)
                    digest.update(chunk)
                actual_sha = digest.hexdigest()
        reader.drain()
    except (BackupCryptoError, tarfile.TarError, OSError) as exc:
        return Check('file-download', 'FAIL', f'文件归档无法读取：{type(exc).__name__}')
    if not found:
        return Check('file-download', 'FAIL', f'文件 {object_key} 不在备份归档中')
    if actual_size != int(expected_size) or actual_sha != expected_sha:
        return Check(
            'file-download', 'FAIL',
            f'文件 {object_key} 内容不一致（归档 {actual_size}B，DB {expected_size}B）',
        )
    return Check('file-download', 'PASS', f'文件 {object_key} 下载校验通过（{actual_size} 字节）')


def _write_report(root: Path, report: dict) -> Path:
    reports = root / 'drill-reports'
    reports.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
    status = report.get('status', 'FAIL').lower()
    path = reports / f'{stamp}-{status}.json'
    report['reportPath'] = str(path)
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    path.write_text(text, encoding='utf-8', newline='\n')
    log_path = path.with_suffix('.log')
    lines = [
        f"drill {report.get('status')} at {report.get('finishedAtIso')}",
        f"backup {report.get('backup', {}).get('directory')}",
        f"scratch {report.get('scratch', {}).get('database')} "
        f"(dropped={report.get('scratch', {}).get('dropped')})",
        f"restored revision {report.get('restore', {}).get('restoredRevision')}",
    ]
    for check in report.get('smoke') or []:
        lines.append(f"  {check['status']:7} {check['name']}: {check['detail']}")
    if report.get('error'):
        lines.append(f"error: {report['error']}")
    log_path.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
    return path


def _max_age_ms(options: DrillOptions, settings: Settings) -> int | None:
    if options.allow_stale:
        return None
    hours = (
        options.max_age_hours
        if options.max_age_hours is not None
        else float(settings.backup_max_age_hours)
    )
    if hours <= 0:
        raise DrillError('max-age 必须大于 0；如需使用陈旧备份请显式加 --allow-stale')
    return int(hours * 3_600_000)


def run_drill(options: DrillOptions, settings: Settings) -> dict:
    started = time.monotonic()
    started_ms = int(time.time() * 1000)
    report: dict = {
        'schemaVersion': REPORT_SCHEMA_VERSION,
        'kind': DRILL_KIND,
        'startedAt': started_ms,
        'startedAtIso': utc_iso(started_ms),
        'status': 'FAIL',
        'mode': 'container' if options.pg_container else 'local',
        'backup': {'directory': options.backup_dir.name},
        'scratch': {'database': '', 'created': False, 'dropped': False, 'keep': options.keep},
        'restore': {'exitCode': None, 'restoredRevision': None},
        'smoke': [],
        'error': None,
    }
    parsed = make_url(options.url)
    password = parsed.password
    source_db = parsed.database or ''
    scratch = _scratch_name(options.scratch_prefix)
    report['scratch']['database'] = scratch
    created = False

    try:
        if not source_db:
            raise DrillError('数据库 URL 未指定数据库名')
        if not parsed.drivername.startswith('postgresql'):
            raise DrillError('恢复演练只支持 PostgreSQL')
        if scratch.lower() in {source_db.lower(), 'postgres', 'template0', 'template1'}:
            raise DrillError('生成的 scratch 数据库名与源数据库/系统库冲突，已中止')

        manifest = read_manifest(options.backup_dir)
        # Reject a stale backup before the scratch database is created, so a stopped
        # nightly job fails the drill instead of quietly proving an old backup restores.
        reject_stale(
            int(manifest.get('createdAt') or 0), _max_age_ms(options, settings),
        )
        code_head = str(manifest.get('alembicRevision') or '')
        if not code_head:
            raise DrillError('manifest 缺少 alembicRevision')
        report['backup'].update({
            'createdAtIso': manifest.get('createdAtIso'),
            'codeHead': code_head,
            'databaseRevision': manifest.get('databaseRevision'),
        })
        spec = _decryptor(manifest, settings)
        dump_entry = _artifact(manifest, 'database')
        if dump_entry is None:
            raise DrillError('manifest 中没有数据库产物')

        maintenance = _clients(parsed, container=options.pg_container, database='postgres')
        existing = maintenance.scalar(
            f"SELECT 1 FROM pg_database WHERE datname = '{scratch}'",
        )
        if existing:
            raise DrillError(f'scratch 数据库已存在，拒绝覆盖：{scratch}')
        maintenance.execute(f'CREATE DATABASE "{scratch}"')
        created = True
        report['scratch']['created'] = True

        target = _clients(parsed, container=options.pg_container, database=scratch)
        command, what = _restore_command(parsed, scratch, options.pg_container)
        dump_path = options.backup_dir / dump_entry['name']
        rc, stderr, size, sha = _stream_to_restore(
            command,
            decrypt_stream(dump_path, spec),
            env=_child_env(parsed),
            password=password,
            what=what,
        )
        report['restore'].update({
            'exitCode': rc,
            'stderr': stderr[-2000:],
            'plaintextBytes': size,
        })
        if rc != 0:
            raise DrillError(f'{what} 退出码 {rc}；见 restore.stderr')
        if size != int(dump_entry.get('plaintextBytes') or -1) or sha != dump_entry.get(
            'plaintextSha256',
        ):
            raise DrillError('恢复时解密的数据库产物摘要与 manifest 不一致（文件被截断或替换）')

        restored = target.scalar('SELECT version_num FROM alembic_version')
        report['restore']['restoredRevision'] = restored
        if str(restored) != code_head:
            report['smoke'].append(Check(
                'alembic-revision', 'FAIL',
                f'恢复后 revision={restored!s}，manifest 代码 head={code_head}',
            ).as_dict())
        else:
            report['smoke'].append(Check(
                'alembic-revision', 'PASS', f'{restored} 与代码 head 一致',
            ).as_dict())

        # Empty data is only acceptable with the explicit opt-in, and --strict overrides
        # even that. Nothing is ever silently skipped.
        empty_ok = options.allow_empty and not options.strict
        report['smoke'].append(_check_session(target, allow_empty=empty_ok).as_dict())
        report['smoke'].append(
            _check_file(
                target, settings, _artifact(manifest, 'files')
                or _artifact(manifest, 's3-objects'),
                options.backup_dir, spec, allow_empty=empty_ok,
            ).as_dict(),
        )
        report['smoke'].append(
            _check_credential(target, settings, allow_empty=empty_ok).as_dict(),
        )

        failed = [check for check in report['smoke'] if check['status'] == 'FAIL']
        report['status'] = 'FAIL' if failed else 'PASS'
        if failed:
            report['error'] = f'{len(failed)} 项 smoke 检查失败'
    except (DrillError, BackupManifestError, BackupCryptoError, OSError) as exc:
        report['status'] = 'FAIL'
        report['error'] = _sanitize(f'{type(exc).__name__}: {exc}', password)
    except Exception as exc:  # never let an unexpected failure masquerade as success
        report['status'] = 'FAIL'
        report['error'] = _sanitize(f'{type(exc).__name__}: {exc}', password)
    finally:
        if created and not options.keep:
            maint = _clients(parsed, container=options.pg_container, database='postgres')
            dropped = False
            try:
                maint.execute(f'DROP DATABASE IF EXISTS "{scratch}" WITH (FORCE)')
                dropped = True
            except DrillError:
                try:
                    maint.execute(f'DROP DATABASE IF EXISTS "{scratch}"')
                    dropped = True
                except DrillError as exc:
                    logger.error('scratch 数据库删除失败：%s', exc)
            report['scratch']['dropped'] = dropped
        report['finishedAt'] = int(time.time() * 1000)
        report['finishedAtIso'] = utc_iso(report['finishedAt'])
        report['elapsedSeconds'] = round(time.monotonic() - started, 3)
        try:
            report_path = _write_report(options.backup_root, report)
            if report['status'] == 'FAIL':
                logger.error('恢复演练失败：%s', report.get('error'))
                alert = run_alert(options.alert_command, report_path)
                if alert.get('configured'):
                    report['alert'] = alert
                    _write_report(options.backup_root, report)
            else:
                logger.info('恢复演练通过，用时 %.3fs', report['elapsedSeconds'])
        except OSError as exc:
            logger.error('演练报告写入失败：%s', type(exc).__name__)
    return report


__all__ = ['DRILL_KIND', 'DrillError', 'DrillOptions', 'run_drill']