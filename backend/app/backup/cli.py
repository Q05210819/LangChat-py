"""Operator CLI for deployment backup, verification, retention and restore drills.

Run it from ``backend/`` so the application's virtualenv (``uv run``) and its ``.env`` are
used::

    uv run python ../deploy/backup.py backup
    uv run python ../deploy/backup.py verify --latest
    uv run python ../deploy/backup.py prune --dry-run
    uv run python ../deploy/backup.py drill --latest

Every subcommand prints one JSON object on stdout; failures exit non-zero so cron/systemd
can alert. Secrets are never printed: the database password is passed to ``pg_dump``
through the environment and scrubbed from captured stderr, and the backup encryption key
only ever exists in the process and the AES-GCM headers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.engine import make_url

from app.backup.alembic import AlembicHeadError, alembic_head
from app.backup.alerts import run_alert
from app.backup.crypto import (
    ENCRYPTOR_AES,
    ENCRYPTOR_AGE,
    BackupCryptoError,
    EncryptorSpec,
    decrypt_stream,
    encrypt_stream,
    key_fingerprint,
    parse_key,
    require_matching_key,
    resolve_encryptor,
)
from app.backup.drill import DrillError, DrillOptions, run_drill
from app.backup.manifest import (
    BackupManifestError,
    artifact_entry,
    build_manifest,
    ensure_fresh,
    file_digest,
    latest_backup,
    manifest_backup_key_fingerprint,
    new_staging_dir,
    now_ms,
    publish,
    write_manifest,
)
from app.backup.retention import RetentionError, prune_backups
from app.backup.sources import (
    BackupSourceError,
    StreamStats,
    database_revision,
    files_tar_chunks,
    pg_dump_chunks,
    resolve_files_plan,
    s3_configured,
    s3_inventory_chunks,
    s3_tar_chunks,
)
from app.settings import Settings

logger = logging.getLogger('app.backup.cli')

EXIT_OK = 0
EXIT_FAIL = 1


def _root(settings: Settings, override: str) -> Path:
    return Path(override).expanduser() if override else Path(settings.backup_root).expanduser()


def _decryptor_for(manifest: dict, settings: Settings) -> EncryptorSpec:
    encryptor = str(manifest.get('encryptor') or '')
    if encryptor == ENCRYPTOR_AES:
        spec = EncryptorSpec(ENCRYPTOR_AES, key=parse_key(settings.backup_encryption_key))
    elif encryptor == ENCRYPTOR_AGE:
        spec = EncryptorSpec(ENCRYPTOR_AGE, age_identity=settings.backup_age_identity or '')
    else:
        raise BackupCryptoError(f'manifest 的加密方式不受支持：{encryptor or "（空）"}')
    # Select the configured key by the fingerprint recorded at backup time. A rotation
    # that dropped the old key then fails here instead of after the first artifact.
    require_matching_key(manifest_backup_key_fingerprint(manifest), spec)
    return spec


def _encryptor_for_backup(args, settings: Settings) -> EncryptorSpec:
    requested = args.encryptor or settings.backup_encryptor
    return resolve_encryptor(
        requested,
        key_value=settings.backup_encryption_key,
        age_recipient=settings.backup_age_recipient or '',
        age_identity=settings.backup_age_identity or '',
    )


def _database_summary(url: str) -> tuple[str, str]:
    parsed = make_url(url)
    return parsed.database or '', parsed.host or '127.0.0.1'


def run_backup(args, settings: Settings) -> dict:
    root = _root(settings, args.out_dir)
    url = args.database_url or settings.database_url
    container = args.pg_container if args.pg_container is not None else settings.backup_pg_container
    requested_files = args.files_source or settings.backup_files_source or 'auto'
    retention_days = int(args.retention_days or settings.retention_backup_days)
    spec = _encryptor_for_backup(args, settings)
    database, database_host = _database_summary(url)

    staging, final = new_staging_dir(root)
    artifacts: list[dict] = []
    skipped: list[dict] = []
    published = False
    try:
        created_at = now_ms()
        revision, reason = database_revision(url, container=container)
        if reason:
            skipped.append({'kind': 'database-revision', 'reason': reason})
        else:
            logger.info('源数据库 revision=%s', revision)

        db_path = _artifact_path(staging, 'database.dump', spec)
        db_result = encrypt_stream(
            pg_dump_chunks(url, container=container), db_path, spec,
        )
        artifacts.append(artifact_entry(
            db_path.name, 'database', db_result,
            extra={'format': 'pg_dump-custom', 'source': 'pg_dump -Fc'},
        ))

        plan = resolve_files_plan(settings, requested_files)
        if plan.kind in ('host', 'docker'):
            stats = StreamStats()
            files_path = _artifact_path(staging, 'files.tar.gz', spec)
            files_result = encrypt_stream(
                files_tar_chunks(plan, stats), files_path, spec,
            )
            artifacts.append(artifact_entry(
                files_path.name, 'files', files_result,
                extra={'source': plan.describe(), **stats.as_dict()},
            ))
        elif plan.kind == 's3':
            # S3 objects are exported below; there is no local volume to tar.
            pass
        else:
            skipped.append({'kind': 'files', 'reason': plan.reason or 'not configured'})

        if s3_configured(settings):
            inventory_stats = StreamStats()
            inventory_path = _artifact_path(staging, 's3-inventory.ndjson', spec)
            inventory_result = encrypt_stream(
                s3_inventory_chunks(settings, inventory_stats), inventory_path, spec,
            )
            artifacts.append(artifact_entry(
                inventory_path.name, 's3-inventory', inventory_result,
                extra={'objects': inventory_stats.files, 'objectBytes': inventory_stats.bytes},
            ))
            object_stats = StreamStats()
            objects_path = _artifact_path(staging, 's3-objects.tar.gz', spec)
            objects_result = encrypt_stream(
                s3_tar_chunks(settings, object_stats), objects_path, spec,
            )
            artifacts.append(artifact_entry(
                objects_path.name, 's3-objects', objects_result,
                extra=object_stats.as_dict(),
            ))
        else:
            skipped.append({'kind': 's3', 'reason': 'LANGCHAT_FILE_STORAGE 不是 S3，未导出对象'})

        manifest = build_manifest(
            created_at=created_at,
            code_head=alembic_head(),
            database_revision=revision,
            encryptor=spec.kind,
            database=database,
            database_host=database_host,
            encryption_active_version=settings.active_encryption_version,
            retention_days=retention_days,
            artifacts=artifacts,
            skipped=skipped,
            backup_key_fingerprint=key_fingerprint(spec),
        )
        write_manifest(staging, manifest)
        publish(staging, final)
        published = True
    finally:
        if not published and staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    summary: dict = {
        'status': 'PASS',
        'backup': final.name,
        'directory': str(final),
        'alembicRevision': manifest['alembicRevision'],
        'databaseRevision': manifest.get('databaseRevision'),
        'encryptor': spec.kind,
        'artifacts': [
            {
                'name': entry['name'],
                'kind': entry['kind'],
                'storedBytes': entry['storedBytes'],
                'plaintextBytes': entry['plaintextBytes'],
                'sha256': entry['storedSha256'],
            }
            for entry in manifest['artifacts']
        ],
        'skipped': skipped,
        'retention': None,
    }

    if args.no_prune:
        summary['retention'] = {'ran': False, 'reason': '--no-prune'}
    else:
        result = prune_backups(
            root, retention_days, dry_run=bool(args.prune_dry_run),
        )
        summary['retention'] = {
            'ran': True,
            'dryRun': bool(args.prune_dry_run),
            'retentionDays': retention_days,
            'removed': [entry.directory.name for entry in result.removed],
            'wouldRemove': [entry.directory.name for entry in result.would_remove],
            'skipped': [
                {'name': entry.directory.name, 'reason': entry.reason}
                for entry in result.entries if entry.action == 'skipped'
            ],
            'freedBytes': result.freed_bytes,
        }
    return summary


def _artifact_path(staging: Path, base: str, spec: EncryptorSpec) -> Path:
    suffix = '.age' if spec.kind == ENCRYPTOR_AGE else '.enc'
    return staging / f'{base}{suffix}'


def _max_age_ms(args, settings: Settings) -> int | None:
    """Return the configured max age, or ``None`` for the explicit ``--allow-stale``."""
    if getattr(args, 'allow_stale', False):
        return None
    hours = getattr(args, 'max_age_hours', None)
    if hours is None:
        hours = settings.backup_max_age_hours
    if hours <= 0:
        raise ValueError('--max-age-hours 必须大于 0；如需使用陈旧备份请显式加 --allow-stale')
    return int(float(hours) * 3_600_000)


def _backup_dir_from_args(
    args, settings: Settings, *, max_age_ms: int | None = None,
) -> Path:
    root = _root(settings, args.out_dir)
    if args.backup_dir:
        directory = Path(args.backup_dir).expanduser()
        if not directory.is_dir():
            raise BackupManifestError(f'备份目录不存在：{directory}')
        return directory
    # Selecting "latest" must not silently pick a backup whose job stopped days ago.
    return latest_backup(root, max_age_ms=max_age_ms)


def run_verify(args, settings: Settings) -> dict:
    max_age_ms = _max_age_ms(args, settings)
    directory = _backup_dir_from_args(args, settings, max_age_ms=max_age_ms)
    manifest = ensure_fresh(directory, max_age_ms)
    spec = _decryptor_for(manifest, settings)
    checks: list[dict] = []
    for entry in manifest['artifacts']:
        path = directory / entry['name']
        check = {'name': entry['name'], 'status': 'PASS'}
        if not path.is_file():
            check.update(status='FAIL', detail='产物不存在')
            checks.append(check)
            continue
        size, sha = file_digest(path)
        if size != int(entry.get('storedBytes') or -1) or sha != entry.get('storedSha256'):
            check.update(status='FAIL', detail='密文大小或 SHA256 与 manifest 不一致')
            checks.append(check)
            continue
        # Decrypt in memory only to prove the key works and the plaintext is intact.
        plain_size = 0
        digest = hashlib.sha256()
        try:
            for chunk in decrypt_stream(path, spec):
                plain_size += len(chunk)
                digest.update(chunk)
        except BackupCryptoError as exc:
            check.update(status='FAIL', detail=str(exc))
            checks.append(check)
            continue
        if plain_size != int(entry.get('plaintextBytes') or -1) or digest.hexdigest() != entry.get(
            'plaintextSha256',
        ):
            check.update(status='FAIL', detail='解密后的明文大小或 SHA256 与 manifest 不一致')
            checks.append(check)
            continue
        check['bytes'] = size
        checks.append(check)

    head_ok = manifest.get('alembicRevision') == alembic_head()
    checks.append({
        'name': 'manifest-revision',
        'status': 'PASS' if head_ok else 'FAIL',
        'detail': f"manifest={manifest.get('alembicRevision')} live={alembic_head()}",
    })
    return {
        'status': 'PASS' if all(item['status'] == 'PASS' for item in checks) else 'FAIL',
        'directory': str(directory),
        'backup': directory.name,
        'createdAtIso': manifest.get('createdAtIso'),
        'checks': checks,
    }


def run_prune(args, settings: Settings) -> dict:
    root = _root(settings, args.out_dir)
    retention_days = int(args.retention_days or settings.retention_backup_days)
    result = prune_backups(root, retention_days, dry_run=bool(args.dry_run))
    return {
        'status': 'PASS',
        'root': str(root),
        'retentionDays': retention_days,
        'dryRun': result.dry_run,
        'cutoffIso': _iso_or_empty(result.cutoff_ms),
        'entries': [
            {
                'name': entry.directory.name,
                'createdAt': entry.created_at,
                'action': entry.action,
                'reason': entry.reason,
                'bytes': entry.bytes,
            }
            for entry in result.entries
        ],
        'freedBytes': result.freed_bytes,
    }


def _iso_or_empty(epoch_ms: int) -> str:
    from app.backup.manifest import utc_iso

    return utc_iso(epoch_ms) if epoch_ms else ''


def run_drill_command(args, settings: Settings) -> dict:
    root = _root(settings, args.out_dir)
    max_age_ms = _max_age_ms(args, settings)
    directory = _backup_dir_from_args(args, settings, max_age_ms=max_age_ms)
    options = DrillOptions(
        url=args.database_url or settings.database_url,
        backup_dir=directory,
        backup_root=root,
        scratch_prefix=args.scratch_prefix or settings.backup_scratch_prefix,
        pg_container=(
            args.pg_container if args.pg_container is not None else settings.backup_pg_container
        ),
        keep=bool(args.keep),
        strict=bool(args.strict),
        allow_empty=bool(args.allow_empty),
        max_age_hours=args.max_age_hours,
        allow_stale=bool(args.allow_stale),
        alert_command=args.alert_command or settings.backup_alert_command or '',
    )
    report = run_drill(options, settings)
    return {
        'status': report['status'],
        'backup': report['backup']['directory'],
        'scratch': report['scratch'],
        'restoredRevision': report['restore']['restoredRevision'],
        'elapsedSeconds': report['elapsedSeconds'],
        'smoke': report['smoke'],
        'reportPath': report.get('reportPath'),
        'error': report.get('error'),
    }


# -- argument parsing ----------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument('--database-url', default='', help='默认取 LANGCHAT_DATABASE_URL')
    parser.add_argument('--out-dir', default='', help='备份根目录，默认取 LANGCHAT_BACKUP_ROOT')
    parser.add_argument(
        '--pg-container', default=None,
        help='在数据库容器内执行 pg_dump/pg_restore（默认取 LANGCHAT_BACKUP_PG_CONTAINER）',
    )


def _add_freshness(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        '--max-age-hours', type=float, default=None,
        help=(
            '拒绝超过该小时数的备份（默认取 LANGCHAT_BACKUP_MAX_AGE_HOURS，48 小时）；'
            '用于发现已停止运行的备份任务'
        ),
    )
    parser.add_argument(
        '--allow-stale', action='store_true',
        help='显式允许使用超过 max-age 的陈旧备份（默认拒绝）',
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='deploy/backup.py',
        description='LangChat 部署级加密备份、校验、保留策略与恢复演练',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    backup = sub.add_parser('backup', help='生成一次加密备份并（默认）清理过期备份')
    _add_common(backup)
    backup.add_argument('--encryptor', choices=['auto', 'aes-256-gcm', 'age'], default='')
    backup.add_argument(
        '--files-source', default='',
        help='auto | none | host:<路径> | docker:<卷名>（默认取 LANGCHAT_BACKUP_FILES_SOURCE）',
    )
    backup.add_argument('--retention-days', type=int, default=0)
    backup.add_argument('--no-prune', action='store_true')
    backup.add_argument('--prune-dry-run', action='store_true')
    backup.add_argument(
        '--alert-command', default='',
        help='失败时执行的命令，报告路径作为末位参数（默认取 LANGCHAT_BACKUP_ALERT_COMMAND）',
    )

    verify = sub.add_parser('verify', help='校验备份产物摘要并确认 manifest revision')
    _add_common(verify)
    verify.add_argument('--backup-dir', default='', help='默认使用最新一份备份')
    verify.add_argument('--latest', action='store_true', help='显式选择最新一份（默认）')
    _add_freshness(verify)
    verify.add_argument(
        '--alert-command', default='',
        help='失败时执行的命令，报告路径作为末位参数（默认取 LANGCHAT_BACKUP_ALERT_COMMAND）',
    )

    prune = sub.add_parser('prune', help='按 manifest 时间删除过期备份')
    _add_common(prune)
    prune.add_argument('--retention-days', type=int, default=0)
    prune.add_argument('--dry-run', action='store_true')

    drill = sub.add_parser('drill', help='恢复最新备份到 scratch 数据库并执行 smoke 检查')
    _add_common(drill)
    drill.add_argument('--backup-dir', default='', help='默认使用最新一份备份')
    drill.add_argument('--latest', action='store_true', help='显式选择最新一份（默认）')
    drill.add_argument('--scratch-prefix', default='')
    drill.add_argument('--keep', action='store_true', help='保留 scratch 数据库以便人工检查')
    drill.add_argument(
        '--allow-empty', action='store_true',
        help='允许空表/空密钥检查通过（仅用于确认的空部署；默认空数据视为失败）',
    )
    drill.add_argument(
        '--strict', action='store_true',
        help='所有跳过项一律视为失败（优先于 --allow-empty）',
    )
    _add_freshness(drill)
    drill.add_argument('--alert-command', default='', help='失败时执行的命令，报告路径作为末位参数')
    return parser


def _fail(message: str) -> dict:
    return {'status': 'FAIL', 'error': message}


def _write_failure_report(root: Path, command: str, summary: dict) -> Path:
    """Persist the failure summary so the alert command can inspect it."""
    reports = root / 'backup-reports'
    reports.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')
    path = reports / f'{stamp}-{command}.json'
    path.write_text(
        json.dumps(summary, ensure_ascii=False, sort_keys=True) + '\n', encoding='utf-8',
    )
    return path


def _alert_failure(args, settings: Settings, command: str, summary: dict) -> dict:
    """Run the configured alert command for a failed backup/verify.

    The drill alerts itself (it has a report path on disk already); this covers the other
    two commands so a failing nightly backup is never silent.
    """
    command_line = getattr(args, 'alert_command', '') or settings.backup_alert_command or ''
    if not command_line.strip():
        return {'configured': False}
    root = _root(settings, args.out_dir)
    try:
        report_path = _write_failure_report(root, command, summary)
        summary['reportPath'] = str(report_path)
    except OSError as exc:
        summary['reportWriteError'] = type(exc).__name__
        report_path = root / 'backup-reports' / f'{command}-failure.json'
    return run_alert(command_line, report_path)


def _safe_message(exc: BaseException, url: str) -> str:
    text = f'{type(exc).__name__}: {exc}'
    try:
        password = make_url(url).password
    except Exception:
        password = None
    if password:
        text = text.replace(password, '***')
    return text


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s',
        stream=sys.stderr,
    )
    settings = Settings()
    url = args.database_url or settings.database_url
    try:
        if args.command == 'backup':
            summary = run_backup(args, settings)
        elif args.command == 'verify':
            summary = run_verify(args, settings)
        elif args.command == 'prune':
            summary = run_prune(args, settings)
        elif args.command == 'drill':
            summary = run_drill_command(args, settings)
        else:  # argparse guarantees this cannot happen
            raise ValueError(f'未知子命令：{args.command}')
    except (
        AlembicHeadError, BackupCryptoError, BackupManifestError, BackupSourceError,
        DrillError, RetentionError, OSError, ValueError,
    ) as exc:
        summary = _fail(_safe_message(exc, url))
        if args.command in ('backup', 'verify'):
            summary['alert'] = _alert_failure(args, settings, args.command, summary)
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return EXIT_FAIL
    if summary.get('status') != 'PASS' and args.command in ('backup', 'verify'):
        summary['alert'] = _alert_failure(args, settings, args.command, summary)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return EXIT_OK if summary.get('status') == 'PASS' else EXIT_FAIL


if __name__ == '__main__':  # pragma: no cover - exercised through deploy/backup.py
    raise SystemExit(main())