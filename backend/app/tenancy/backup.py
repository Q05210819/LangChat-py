"""Per-tenant backup / restore / export CLI (SaaS Wave 5-D).

Four subcommands, all driven by an explicit organization id so the operator never has to
rely on ambient tenant context:

``export``
    Stream the redacted NDJSON DSAR export (reuses :mod:`app.tenancy.export`). No secrets
    leave the database.

``backup``
    Write a self-contained directory for one tenant: ``manifest.json`` (per-table row
    counts + SHA-256, per-file digests, required account ids, key version, Alembic
    revision), ``data.ndjson`` (one tagged row per line, **un-redacted** so encrypted
    credential ciphertext can be restored verbatim, never plaintext), ``files/`` (the raw
    stored-object bytes) and ``checkpoints.ndjson`` (LangGraph saver rows on PostgreSQL).
    The directory is assembled in a temporary sibling and atomically renamed into place;
    a failure never leaves a half-written backup.

``verify``
    Re-hash ``data.ndjson``, every file and ``checkpoints.ndjson`` against the manifest and
    confirm every ``requiredAccountIds`` row still exists. Read-only.

``restore``
    Recreate ``--target-org`` from a backup directory. The row inserts (and, on
    PostgreSQL, checkpoint inserts) happen inside one SQL transaction that rolls back on
    any row-count or integrity mismatch, so a partial database restore never becomes
    visible. Stored-file bytes are copied outside that transaction, so on a late failure
    they may be orphaned in the object store; re-running restore (after removing the
    rolled-back target) overwrites them idempotently. Restoring into an existing
    organization is refused. A backup that excludes files (``filesExcluded``) is refused.

The CLI exits non-zero on every failure. ``backup --allow-missing-files`` completes but
records ``filesExcluded: true`` and exits with code 3 so a data-only recovery cannot be
mistaken for a complete backup.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import Table, bindparam, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import Account, Credential, Organization, now_ms
from app.db import Base, Database
from app.files.entities import StoredFile
from app.files.factory import create_storage
from app.runtime.entities import Run
from app.settings import Settings
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import LIFECYCLE_ACTIVE, CheckpointThread
from app.tenancy.export import ALEMBIC_REVISION, SCHEMA_VERSION, export_stream, export_tables, line

BACKUP_SCHEMA_VERSION = 1
BACKUP_KIND = 'tenant-backup'
MANIFEST_NAME = 'manifest.json'
DATA_NAME = 'data.ndjson'
CHECKPOINTS_NAME = 'checkpoints.ndjson'
FILES_DIR = 'files'
# Checkpoint saver tables, parents first so a restore never inserts an orphan.
SAVER_TABLES = ('checkpoints', 'checkpoint_writes', 'checkpoint_blobs')
_INT_CHUNK = 500


# -- results -------------------------------------------------------------------------


@dataclass
class BackupResult:
    organization_id: str
    out_dir: str
    tables: int
    rows: int
    files: int
    files_excluded: bool


@dataclass
class VerifyResult:
    organization_id: str
    tables: int
    rows: int
    files: int
    checkpoints: int


@dataclass
class RestoreResult:
    organization_id: str
    tables: int
    rows: int
    files: int


# -- small helpers -------------------------------------------------------------------


def _where(table: Table, organization_id: str):
    if 'organization_id' in table.c:
        return table.c.organization_id == organization_id
    return table.c.id == organization_id


def _deadline(max_seconds: float) -> float:
    return time.monotonic() + max(1.0, float(max_seconds))


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise PlatformError(
            'TENANT_BACKUP_TIMEOUT', '备份超过时间上限，未生成半成品', 504,
        )


def _account_fk_columns(table: Table) -> list[str]:
    columns = []
    for fk in table.foreign_keys:
        if fk.column.table.name == 'accounts' and fk.column.name == 'id':
            columns.append(fk.parent.name)
    return columns


def _file_target(files_dir: Path, object_key: str) -> Path:
    parts = [part for part in object_key.replace('\\', '/').split('/') if part not in ('', '.')]
    if not parts or any(part == '..' for part in parts):
        raise PlatformError('TENANT_BACKUP_FILE_KEY', f'非法存储对象键：{object_key}', 500)
    root = files_dir.resolve()
    target = files_dir.joinpath(*parts).resolve()
    if target == root or root not in target.parents:
        raise PlatformError('TENANT_BACKUP_FILE_KEY', f'非法存储对象键：{object_key}', 500)
    return target


def _self_fk_column(table: Table) -> str | None:
    for fk in table.foreign_keys:
        if fk.column.table is table:
            return fk.parent.name
    return None


def _primary_key_name(table: Table) -> str | None:
    columns = list(table.primary_key.columns)
    return columns[0].name if columns else None


def _coerce(column, value: Any) -> Any:
    """Coerce a JSON value back to the Python type the ORM column expects."""
    if value is None:
        return None
    try:
        python_type = column.type.python_type
    except NotImplementedError:  # pragma: no cover - exotic types keep raw value
        return value
    try:
        if python_type is bool:
            return value if isinstance(value, bool) else bool(value)
        if python_type is int:
            return value if isinstance(value, int) and not isinstance(value, bool) else int(value)
        if python_type is float:
            return float(value)
        if python_type is Decimal:
            return value if isinstance(value, Decimal) else Decimal(str(value))
        if python_type is bytes:
            return bytes.fromhex(value) if isinstance(value, str) else bytes(value)
        if python_type is datetime:
            return value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:  # pragma: no cover - malformed backup guard
        raise PlatformError(
            'TENANT_RESTORE_BAD_VALUE',
            f'字段 {column.table.name}.{column.name} 的值无法还原：{value!r}',
            422,
        ) from exc
    return value


# -- export --------------------------------------------------------------------------


async def _require_org(db: AsyncSession, organization_id: str) -> dict:
    table = Base.metadata.tables['organizations']
    row = (await db.execute(select(table).where(table.c.id == organization_id))).first()
    if row is None:
        raise PlatformError('TENANT_NOT_FOUND', f'组织不存在：{organization_id}', 404)
    return dict(row._mapping)


async def export_tenant(
    settings: Settings, database: Database, organization_id: str, out: str,
) -> None:
    """Write the redacted NDJSON DSAR export to ``out`` (``-`` for stdout)."""
    async with database.sessions() as db:
        await _require_org(db, organization_id)
    if out == '-':
        async for chunk in export_stream(settings, database, organization_id):
            sys.stdout.write(chunk)
        sys.stdout.flush()
        return
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', encoding='utf-8', newline='\n') as handle:
        async for chunk in export_stream(settings, database, organization_id):
            handle.write(chunk)


# -- backup: raw data -----------------------------------------------------------------


async def _iter_rows(
    db: AsyncSession, table: Table, organization_id: str, *, chunk_rows: int, deadline: float,
) -> AsyncIterator[dict]:
    """Yield every row of one table for the org, un-redacted, in primary-key order."""
    where = _where(table, organization_id)
    order = list(table.primary_key.columns)
    offset = 0
    take = max(chunk_rows, 1)
    while True:
        _check_deadline(deadline)
        statement = select(table).where(where).limit(take).offset(offset)
        if order:
            statement = statement.order_by(*order)
        rows = (await db.execute(statement)).all()
        if not rows:
            return
        for row in rows:
            yield dict(row._mapping)
        if len(rows) < take:
            return
        offset += len(rows)


async def _write_data(
    settings: Settings, db: AsyncSession, organization_id: str, data_path: Path, deadline: float,
) -> tuple[list[dict], list[str], int]:
    chunk_rows = settings.tenant_backup_chunk_rows
    tables_meta: list[dict] = []
    accounts: set[str] = set()
    total = 0
    with data_path.open('w', encoding='utf-8', newline='\n') as handle:
        for table in export_tables():
            hasher = hashlib.sha256()
            count = 0
            account_columns = _account_fk_columns(table)
            async for row in _iter_rows(
                db, table, organization_id, chunk_rows=chunk_rows, deadline=deadline,
            ):
                for column in account_columns:
                    value = row.get(column)
                    if value:
                        accounts.add(value)
                payload = line({'type': 'table', 'table': table.name, 'row': row})
                handle.write(payload)
                hasher.update(payload.encode('utf-8'))
                count += 1
            tables_meta.append(
                {'name': table.name, 'count': count, 'sha256': hasher.hexdigest()},
            )
            total += count
    return tables_meta, sorted(accounts), total


# -- backup: files -------------------------------------------------------------------


async def _backup_files(
    settings: Settings, db: AsyncSession, organization_id: str, files_dir: Path,
    *, allow_missing: bool, deadline: float,
) -> tuple[list[dict], bool]:
    rows = (
        await db.execute(
            select(StoredFile.object_key, StoredFile.platform, StoredFile.size, StoredFile.sha256)
            .where(StoredFile.organization_id == organization_id)
            .order_by(StoredFile.object_key),
        )
    ).all()
    if not rows:
        return [], False

    try:
        storage = create_storage(settings)
    except PlatformError as exc:
        if allow_missing:
            return [], True
        raise PlatformError(
            'TENANT_BACKUP_FILES_UNAVAILABLE', f'对象存储不可用，无法备份文件字节：{exc.code}', 503,
        ) from exc

    entries: list[dict] = []
    missing = False
    for object_key, platform, expected_size, expected_sha in rows:
        _check_deadline(deadline)
        if (platform or storage.platform) != storage.platform:
            if allow_missing:
                missing = True
                continue
            raise PlatformError(
                'TENANT_BACKUP_FILES_UNAVAILABLE',
                f'对象 {object_key} 的存储后端与当前配置不一致，无法读取', 503,
            )
        try:
            if not storage.exists(object_key):
                if allow_missing:
                    missing = True
                    continue
                raise PlatformError('TENANT_BACKUP_FILE_MISSING', f'对象缺失：{object_key}', 502)
            digest = hashlib.sha256()
            written = 0
            target = _file_target(files_dir, object_key)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open('wb') as out:
                for chunk in storage.iter_chunks(object_key):
                    digest.update(chunk)
                    written += len(chunk)
                    out.write(chunk)
        except PlatformError:
            if allow_missing:
                missing = True
                continue
            raise
        computed = digest.hexdigest()
        if (expected_sha and computed != expected_sha) or (expected_size and written != expected_size):
            if allow_missing:
                missing = True
                target.unlink(missing_ok=True)
                continue
            raise PlatformError(
                'TENANT_BACKUP_FILE_CORRUPT', f'对象内容与元数据不符：{object_key}', 502,
            )
        entries.append({'objectKey': object_key, 'size': written, 'sha256': computed})
    return entries, missing


# -- backup: checkpoints (PostgreSQL only) -------------------------------------------


def _encode_value(data_type: str, value: Any) -> Any:
    if value is None:
        return None
    if data_type == 'bytea' or isinstance(value, (bytes, bytearray, memoryview)):
        return {'$bytes': bytes(value).hex()}
    if data_type in ('json', 'jsonb'):
        return value
    if data_type.startswith('timestamp') or data_type == 'date':
        return {'$datetime': value.isoformat()} if isinstance(value, datetime) else value
    if data_type == 'uuid':
        return str(value)
    if data_type in ('numeric', 'decimal'):
        return {'$decimal': str(value)}
    if isinstance(value, Decimal):
        return {'$decimal': str(value)}
    return value


def _decode_value(data_type: str, value: Any) -> Any:
    if isinstance(value, dict):
        if '$bytes' in value:
            return bytes.fromhex(value['$bytes'])
        if '$datetime' in value:
            return datetime.fromisoformat(value['$datetime'])
        if '$decimal' in value:
            return Decimal(value['$decimal'])
        return value
    if data_type in ('json', 'jsonb') and not isinstance(value, str):
        return json.dumps(value)
    if data_type in ('numeric', 'decimal') and value is not None:
        return Decimal(str(value))
    return value


async def _org_thread_ids(db: AsyncSession, organization_id: str) -> list[str]:
    registered = (
        await db.execute(
            select(CheckpointThread.thread_id).where(
                CheckpointThread.organization_id == organization_id,
            ),
        )
    ).scalars().all()
    referenced = (
        await db.execute(
            select(Run.checkpoint_thread_id).where(
                Run.organization_id == organization_id,
                Run.checkpoint_thread_id.is_not(None),
            ),
        )
    ).scalars().all()
    return sorted({value for value in [*registered, *referenced] if value})


async def _saver_exists(db: AsyncSession, table: str) -> bool:
    value = await db.scalar(text('SELECT to_regclass(:name) IS NOT NULL'), {'name': table})
    return bool(value)


async def _saver_column_types(db: AsyncSession, table: str) -> dict[str, str]:
    rows = (
        await db.execute(
            text(
                'SELECT column_name, data_type FROM information_schema.columns '
                'WHERE table_name = :table AND table_schema = current_schema() '
                'ORDER BY ordinal_position',
            ),
            {'table': table},
        )
    ).all()
    return {name: data_type for name, data_type in rows}


async def _backup_checkpoints(
    db: AsyncSession, organization_id: str, path: Path, deadline: float,
) -> dict:
    if db.get_bind().dialect.name != 'postgresql':
        path.write_bytes(b'')
        return {'threads': 0, 'rows': 0, 'available': False, 'sha256': hashlib.sha256(b'').hexdigest()}

    thread_ids = await _org_thread_ids(db, organization_id)
    hasher = hashlib.sha256()
    rows_written = 0
    with path.open('w', encoding='utf-8', newline='\n') as handle:
        if thread_ids:
            for table in SAVER_TABLES:
                if not await _saver_exists(db, table):
                    continue
                column_types = await _saver_column_types(db, table)
                for start in range(0, len(thread_ids), _INT_CHUNK):
                    _check_deadline(deadline)
                    batch = thread_ids[start:start + _INT_CHUNK]
                    statement = text(
                        f'SELECT * FROM {table} WHERE thread_id IN :ids ORDER BY thread_id',
                    ).bindparams(bindparam('ids', expanding=True))
                    rows = (await db.execute(statement, {'ids': batch})).all()
                    for row in rows:
                        encoded = {
                            name: _encode_value(column_types.get(name, ''), value)
                            for name, value in dict(row._mapping).items()
                        }
                        payload = line({'table': table, 'row': encoded})
                        handle.write(payload)
                        hasher.update(payload.encode('utf-8'))
                        rows_written += 1
    return {
        'threads': len(thread_ids),
        'rows': rows_written,
        'available': True,
        'sha256': hasher.hexdigest(),
    }


# -- backup: orchestration -----------------------------------------------------------


async def backup_tenant(
    settings: Settings,
    database: Database,
    organization_id: str,
    out_dir: str,
    *,
    allow_missing_files: bool = False,
    max_seconds: float | None = None,
) -> BackupResult:
    destination = Path(out_dir)
    if destination.exists():
        raise PlatformError('TENANT_BACKUP_TARGET_EXISTS', f'目标目录已存在：{destination}', 400)
    destination.parent.mkdir(parents=True, exist_ok=True)
    deadline = _deadline(max_seconds or settings.tenant_backup_max_seconds)

    temp_dir = Path(
        tempfile.mkdtemp(prefix=f'.{destination.name}.tmp-', dir=str(destination.parent)),
    )
    try:
        # Bypass is scoped to reading exactly one organization's rows by explicit id; each
        # query still filters on organization_id, so nothing outside the tenant is read.
        with tenant_bypass('tenant backup: read one organization by explicit org id'):
            async with database.sessions() as db:
                org_row = await _require_org(db, organization_id)
                tables_meta, accounts, rows = await _write_data(
                    settings, db, organization_id, temp_dir / DATA_NAME, deadline,
                )
                files, files_excluded = await _backup_files(
                    settings, db, organization_id, temp_dir / FILES_DIR,
                    allow_missing=allow_missing_files, deadline=deadline,
                )
                checkpoints = await _backup_checkpoints(
                    db, organization_id, temp_dir / CHECKPOINTS_NAME, deadline,
                )
                key_versions = await _credential_key_versions(db, organization_id)

        manifest = {
            'schemaVersion': BACKUP_SCHEMA_VERSION,
            'kind': BACKUP_KIND,
            'exportSchemaVersion': SCHEMA_VERSION,
            'organizationId': organization_id,
            'organizationSlug': org_row.get('slug'),
            'generatedAt': now_ms(),
            'alembicRevision': ALEMBIC_REVISION,
            'tables': tables_meta,
            'files': files,
            'checkpoints': checkpoints,
            'requiredAccountIds': accounts,
            # Record every distinct credential key version, not just the highest: a restore
            # must be able to decrypt *all* credentials, and an old row encrypted under a
            # rotated-out version would otherwise only fail at first use after restore.
            'encryptionKeyVersions': key_versions,
            # Historical scalar kept for readers that only understand the old shape.
            'encryptionKeyVersion': key_versions[-1] if key_versions else None,
            'secretsExcluded': False,
            'filesExcluded': files_excluded,
        }
        (temp_dir / MANIFEST_NAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n',
            encoding='utf-8', newline='\n',
        )
        os.replace(temp_dir, destination)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    return BackupResult(
        organization_id=organization_id,
        out_dir=str(destination),
        tables=len(tables_meta),
        rows=rows,
        files=len(files),
        files_excluded=files_excluded,
    )


async def _credential_key_versions(db: AsyncSession, organization_id: str) -> list[str]:
    versions = (
        await db.execute(
            select(Credential.key_version).where(Credential.organization_id == organization_id),
        )
    ).scalars().all()
    return sorted({value for value in versions if value})


def _manifest_key_versions(manifest: dict) -> list[str]:
    """Distinct credential key versions recorded in a manifest.

    Older manifests carry only the scalar ``encryptionKeyVersion``; accept both shapes.
    """
    versions = manifest.get('encryptionKeyVersions')
    if versions is None:
        scalar = manifest.get('encryptionKeyVersion')
        return [str(scalar)] if scalar else []
    if not isinstance(versions, list) or not all(isinstance(item, str) for item in versions):
        raise PlatformError('TENANT_BACKUP_MANIFEST', 'manifest.json 的密钥版本字段无效', 400)
    return sorted({item for item in versions if item})


def _preflight_key_versions(manifest: dict, settings: Settings) -> None:
    """Refuse a restore whose credentials cannot all be decrypted by the configured ring.

    Runs before the verify pass and the restore transaction, so an incomplete key ring
    is reported as such instead of producing a "successful" restore whose credentials fail
    on first use. Only version labels appear in the error — never key material.
    """
    versions = _manifest_key_versions(manifest)
    if not versions:
        return
    ring = settings.encryption_key_ring
    missing = [version for version in versions if version not in ring]
    if not missing:
        return
    if not ring:
        raise PlatformError(
            'TENANT_RESTORE_NO_KEY',
            f'备份凭据使用了密钥版本 {", ".join(missing)}，但未配置加密密钥环'
            '（LANGNEXA_ENCRYPTION_MASTER_KEY 或 LANGNEXA_ENCRYPTION_KEYS）',
            409,
        )
    raise PlatformError(
        'TENANT_RESTORE_KEY_MISSING',
        f'备份凭据使用了密钥版本 {", ".join(missing)}，当前密钥环仅包含 '
        f'{", ".join(sorted(ring))}；缺少版本的凭据在恢复后将无法解密，'
        '请先补全密钥环后重试',
        409,
    )


# -- verify --------------------------------------------------------------------------


def _load_manifest(in_dir: Path) -> dict:
    path = in_dir / MANIFEST_NAME
    if not path.is_file():
        raise PlatformError('TENANT_BACKUP_MANIFEST', f'缺少 manifest.json：{in_dir}', 400)
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise PlatformError('TENANT_BACKUP_MANIFEST', 'manifest.json 无法解析', 400) from exc
    required = {'schemaVersion', 'kind', 'organizationId', 'tables', 'files', 'checkpoints'}
    if not isinstance(manifest, dict) or not required.issubset(manifest):
        raise PlatformError('TENANT_BACKUP_MANIFEST', 'manifest.json 结构不完整', 400)
    if manifest['kind'] != BACKUP_KIND:
        raise PlatformError('TENANT_BACKUP_MANIFEST', '备份类型不匹配', 400)
    if manifest.get('alembicRevision') != ALEMBIC_REVISION:
        raise PlatformError(
            'TENANT_BACKUP_REVISION',
            f"备份迁移版本 {manifest.get('alembicRevision')!r} 与当前 {ALEMBIC_REVISION!r} 不一致",
            409,
        )
    _manifest_key_versions(manifest)
    return manifest


def _rehash_data(data_path: Path) -> dict[str, tuple[int, str]]:
    if not data_path.is_file():
        raise PlatformError('TENANT_BACKUP_DATA', f'缺少 {DATA_NAME}', 400)
    hashers: dict[str, Any] = {}
    counts: dict[str, int] = {}
    with data_path.open('r', encoding='utf-8', newline='') as handle:
        for raw in handle:
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw)
            except ValueError as exc:
                raise PlatformError('TENANT_BACKUP_INTEGRITY', f'{DATA_NAME} 含有无法解析的行', 502) from exc
            if obj.get('type') != 'table':
                continue
            name = obj['table']
            hashers.setdefault(name, hashlib.sha256()).update(raw.encode('utf-8'))
            counts[name] = counts.get(name, 0) + 1
    return {name: (counts[name], hashers[name].hexdigest()) for name in counts}


async def verify_backup(
    settings: Settings, database: Database, in_dir: str,
) -> VerifyResult:
    directory = Path(in_dir)
    manifest = _load_manifest(directory)

    expected = {entry['name']: (int(entry['count']), entry['sha256']) for entry in manifest['tables']}
    actual = _rehash_data(directory / DATA_NAME)
    extra = sorted(set(actual) - set(expected))
    if extra:
        raise PlatformError(
            'TENANT_BACKUP_INTEGRITY',
            f'data.ndjson 含有 manifest 未声明的表：{extra}',
            502,
        )
    # A table with zero rows contributes no lines, so its absence from ``actual`` is the
    # empty content the backup hashed; compare against the empty digest.
    empty_digest = hashlib.sha256(b'').hexdigest()
    for name, (count, digest) in expected.items():
        actual_count, actual_digest = actual.get(name, (0, empty_digest))
        if count != actual_count or digest != actual_digest:
            raise PlatformError(
                'TENANT_BACKUP_INTEGRITY', f'表 {name} 的行数或摘要与 manifest 不一致', 502,
            )

    file_count = 0
    for entry in manifest['files']:
        target = _file_target(directory / FILES_DIR, entry['objectKey'])
        if not target.is_file():
            raise PlatformError(
                'TENANT_BACKUP_FILE_MISSING', f'备份缺少文件：{entry["objectKey"]}', 502,
            )
        digest = hashlib.sha256()
        size = 0
        with target.open('rb') as handle:
            for chunk in iter(lambda: handle.read(65536), b''):
                digest.update(chunk)
                size += len(chunk)
        if size != entry['size'] or digest.hexdigest() != entry['sha256']:
            raise PlatformError(
                'TENANT_BACKUP_INTEGRITY', f'文件 {entry["objectKey"]} 与 manifest 不一致', 502,
            )
        file_count += 1

    checkpoints_meta = manifest['checkpoints']
    checkpoints_path = directory / CHECKPOINTS_NAME
    if not checkpoints_path.is_file():
        raise PlatformError('TENANT_BACKUP_DATA', f'缺少 {CHECKPOINTS_NAME}', 400)
    digest = hashlib.sha256(checkpoints_path.read_bytes()).hexdigest()
    if digest != checkpoints_meta.get('sha256'):
        raise PlatformError('TENANT_BACKUP_INTEGRITY', 'checkpoints.ndjson 摘要与 manifest 不一致', 502)

    account_ids = manifest.get('requiredAccountIds') or []
    async with database.sessions() as db:
        for account_id in account_ids:
            found = await db.scalar(select(Account.id).where(Account.id == account_id))
            if not found:
                raise PlatformError(
                    'TENANT_BACKUP_ACCOUNT_MISSING',
                    f'备份需要的全局账号不存在：{account_id}', 409,
                )

    return VerifyResult(
        organization_id=manifest['organizationId'],
        tables=len(expected),
        rows=sum(count for count, _ in expected.values()),
        files=file_count,
        checkpoints=int(checkpoints_meta.get('rows', 0)),
    )


# -- restore -------------------------------------------------------------------------


def _read_data_grouped(data_path: Path) -> dict[str, list[dict]]:
    if not data_path.is_file():
        raise PlatformError('TENANT_BACKUP_DATA', f'缺少 {DATA_NAME}', 400)
    grouped: dict[str, list[dict]] = {}
    with data_path.open('r', encoding='utf-8', newline='') as handle:
        for raw in handle:
            if not raw.strip():
                continue
            obj = json.loads(raw)
            if obj.get('type') != 'table':
                continue
            grouped.setdefault(obj['table'], []).append(obj['row'])
    return grouped


def _restore_organization_row(row: dict) -> dict:
    restored = dict(row)
    restored['lifecycle_state'] = LIFECYCLE_ACTIVE
    restored['deleted_at'] = None
    restored['deactivated_at'] = None
    return restored


def _ordered_self_fk(rows: list[dict], parent_column: str, key_column: str) -> list[dict]:
    remaining = list(rows)
    inserted: set[str] = set()
    ordered: list[dict] = []
    while remaining:
        progressed = False
        for row in list(remaining):
            parent = row.get(parent_column)
            if parent is None or parent in inserted:
                ordered.append(row)
                key = row.get(key_column)
                if key is not None:
                    inserted.add(key)
                remaining.remove(row)
                progressed = True
        if not progressed:
            # Cycle or dangling parent: hand the rest to the DB (deferred FK on SQLite,
            # topological order on PostgreSQL makes this unreachable in practice).
            ordered.extend(remaining)
            break
    return ordered


async def _insert_rows(db: AsyncSession, table: Table, rows: list[dict]) -> None:
    if not rows:
        return
    columns = [column for column in table.columns]
    prepared = [
        {column.name: _coerce(column, row.get(column.name)) for column in columns if column.name in row}
        for row in rows
    ]
    parent_column = _self_fk_column(table)
    if parent_column:
        key_column = _primary_key_name(table)
        if key_column and key_column != parent_column:
            for row in _ordered_self_fk(prepared, parent_column, key_column):
                await db.execute(table.insert().values(**row))
            return
    for start in range(0, len(prepared), _INT_CHUNK):
        batch = prepared[start:start + _INT_CHUNK]
        await db.execute(table.insert(), batch)


async def _restore_files(settings: Settings, manifest: dict, files_dir: Path) -> int:
    entries = manifest['files']
    if not entries:
        return 0
    storage = create_storage(settings)
    restored = 0
    for entry in entries:
        object_key = entry['objectKey']
        source = _file_target(files_dir, object_key)
        if not source.is_file():
            raise PlatformError('TENANT_BACKUP_FILE_MISSING', f'备份缺少文件：{object_key}', 502)
        path_for = getattr(storage, 'path_for', None)
        if path_for is not None:
            target = path_for(object_key)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open('rb') as src, target.open('wb') as out:
                shutil.copyfileobj(src, out)
        else:
            async def _chunks():
                with source.open('rb') as handle:
                    while True:
                        data = handle.read(65536)
                        if not data:
                            break
                        yield data

            await storage.write(object_key, _chunks(), max(int(entry['size']), 1))
        restored += 1
    return restored


async def _restore_checkpoints(
    db: AsyncSession, manifest: dict, checkpoints_path: Path, organization_id: str,
) -> int:
    meta = manifest['checkpoints']
    if not meta.get('available'):
        return 0
    if db.get_bind().dialect.name != 'postgresql':
        # Backups taken on SQLite carry no saver rows; nothing to restore.
        return 0
    grouped: dict[str, list[dict]] = {}
    with checkpoints_path.open('r', encoding='utf-8', newline='') as handle:
        for raw in handle:
            if not raw.strip():
                continue
            obj = json.loads(raw)
            grouped.setdefault(obj['table'], []).append(obj['row'])
    restored = 0
    for table in SAVER_TABLES:
        rows = grouped.get(table)
        if not rows:
            continue
        column_types = await _saver_column_types(db, table)
        for row in rows:
            decoded = {
                name: _decode_value(column_types.get(name, ''), value)
                for name, value in row.items()
            }
            names = list(decoded)
            placeholders = ', '.join(f':{name}' for name in names)
            await db.execute(
                text(f'INSERT INTO {table} ({", ".join(names)}) VALUES ({placeholders})'), decoded,
            )
            restored += 1
    return restored


async def restore_backup(
    settings: Settings,
    database: Database,
    in_dir: str,
    target_org: str,
) -> RestoreResult:
    directory = Path(in_dir)
    manifest = _load_manifest(directory)
    if manifest['organizationId'] != target_org:
        raise PlatformError(
            'TENANT_RESTORE_ORG_MISMATCH',
            f'目标组织 {target_org} 与备份组织 {manifest["organizationId"]} 不一致', 400,
        )
    if manifest.get('filesExcluded'):
        raise PlatformError(
            'TENANT_RESTORE_INCOMPLETE', '备份排除了文件字节（filesExcluded），拒绝恢复', 409,
        )

    # Fail fast if the target already exists, before doing the expensive verify pass.
    async with database.sessions() as db:
        occupied = await db.scalar(select(Organization.id).where(Organization.id == target_org))
    if occupied:
        raise PlatformError('TENANT_RESTORE_TARGET_EXISTS', f'目标组织已存在：{target_org}', 409)

    # Key coverage is checked before the verify pass and the restore transaction: an
    # incomplete key ring must fail as a key problem, not as a broken restore.
    _preflight_key_versions(manifest, settings)

    # verify() re-hashes everything and confirms required global accounts still exist.
    await verify_backup(settings, database, in_dir)

    table_counts = {entry['name']: int(entry['count']) for entry in manifest['tables']}
    if table_counts.get('credentials', 0) > 0 and not settings.encryption_key_ring:
        raise PlatformError(
            'TENANT_RESTORE_NO_KEY',
            '备份包含加密凭据，但未配置 LANGNEXA_ENCRYPTION_MASTER_KEY 或 '
            'LANGNEXA_ENCRYPTION_KEYS，无法完成还原',
            409,
        )

    grouped = _read_data_grouped(directory / DATA_NAME)

    async with database.sessions.begin() as db:
        existing = await db.scalar(select(Organization.id).where(Organization.id == target_org))
        if existing:
            raise PlatformError(
                'TENANT_RESTORE_TARGET_EXISTS', f'目标组织已存在：{target_org}', 409,
            )
        if db.get_bind().dialect.name == 'sqlite':
            await db.execute(text('PRAGMA defer_foreign_keys = ON'))

        total_rows = 0
        for table in export_tables():
            rows = grouped.get(table.name, [])
            if table.name == 'organizations':
                rows = [_restore_organization_row(row) for row in rows]
            await _insert_rows(db, table, rows)
            total_rows += len(rows)
        await db.flush()

        # Row counts must match the manifest exactly inside the transaction.
        for table in export_tables():
            expected = table_counts.get(table.name, 0)
            actual = int(
                await db.scalar(
                    select(func.count()).select_from(table).where(_where(table, target_org)),
                )
                or 0,
            )
            if actual != expected:
                raise PlatformError(
                    'TENANT_BACKUP_INTEGRITY',
                    f'还原后表 {table.name} 行数 {actual} 与 manifest {expected} 不一致',
                    502,
                )

        files_restored = await _restore_files(settings, manifest, directory / FILES_DIR)
        checkpoints_restored = await _restore_checkpoints(
            db, manifest, directory / CHECKPOINTS_NAME, target_org,
        )
        if checkpoints_restored != int(manifest['checkpoints'].get('rows', 0)):
            raise PlatformError(
                'TENANT_BACKUP_INTEGRITY', '还原后 checkpoint 行数与 manifest 不一致', 502,
            )

    return RestoreResult(
        organization_id=target_org,
        tables=len(table_counts),
        rows=total_rows,
        files=files_restored,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.tenancy.backup',
        description='LangNexa 单租户备份 / 恢复 / 导出 / 校验',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_export = sub.add_parser('export', help='导出单个组织的脱敏 NDJSON（DSAR）')
    p_export.add_argument('--org', required=True)
    p_export.add_argument('--out', required=True, help='输出文件路径，- 表示标准输出')

    p_backup = sub.add_parser('backup', help='备份单个组织到目录')
    p_backup.add_argument('--org', required=True)
    p_backup.add_argument('--out-dir', required=True)
    p_backup.add_argument('--allow-missing-files', action='store_true')
    p_backup.add_argument('--max-seconds', type=float, default=None)

    p_verify = sub.add_parser('verify', help='校验备份目录')
    p_verify.add_argument('--in-dir', required=True)

    p_restore = sub.add_parser('restore', help='从备份目录还原到目标组织')
    p_restore.add_argument('--in-dir', required=True)
    p_restore.add_argument('--target-org', required=True)
    return parser


async def _dispatch(args: argparse.Namespace, settings: Settings, database: Database) -> int:
    if args.command == 'export':
        await export_tenant(settings, database, args.org, args.out)
        return 0
    if args.command == 'backup':
        result = await backup_tenant(
            settings, database, args.org, args.out_dir,
            allow_missing_files=args.allow_missing_files, max_seconds=args.max_seconds,
        )
        return 3 if result.files_excluded else 0
    if args.command == 'verify':
        await verify_backup(settings, database, args.in_dir)
        return 0
    if args.command == 'restore':
        await restore_backup(settings, database, args.in_dir, args.target_org)
        return 0
    raise PlatformError('TENANT_BACKUP_USAGE', f'未知子命令：{args.command}', 400)


async def _main_async(args: argparse.Namespace, settings: Settings, database: Database) -> int:
    try:
        return await _dispatch(args, settings, database)
    finally:
        await database.close()


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = Settings()
    database = Database(settings)
    try:
        return asyncio.run(_main_async(args, settings, database))
    except PlatformError as exc:
        print(f'ERROR {exc.code}: {exc.message}', file=sys.stderr)
        return 2


if __name__ == '__main__':  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = [
    'BackupResult',
    'RestoreResult',
    'VerifyResult',
    'backup_tenant',
    'export_tenant',
    'main',
    'restore_backup',
    'verify_backup',
]
