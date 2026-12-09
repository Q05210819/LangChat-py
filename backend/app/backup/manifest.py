"""Backup directory layout and the ``manifest.json`` contract.

A backup is one directory under ``LANGCHAT_BACKUP_ROOT``::

    <root>/20261208T031500Z-ab12cd/
        manifest.json
        database.dump.enc
        files.tar.gz.enc
        s3-objects.tar.gz.enc        (only when S3 is configured)
        s3-inventory.ndjson.enc

``manifest.json`` itself is metadata only (names, sizes, digests, revisions); it carries
no credential material or ciphertext, so it may stay readable for operators and for
retention. Every *payload* artifact is encrypted by :mod:`app.backup.crypto`.

Directories are assembled in a hidden sibling and renamed into place only after the
manifest is written, so a crash never leaves a directory that looks like a valid backup.
"""

from __future__ import annotations

import json
import os
import platform
import secrets
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.backup.crypto import EncryptionResult

KIND = 'deployment-backup'
SCHEMA_VERSION = 1
MANIFEST_NAME = 'manifest.json'
_DIGEST_CHUNK = 1 << 20


class BackupManifestError(RuntimeError):
    """The directory is not one of our complete backups."""


@dataclass(frozen=True)
class ManifestInfo:
    directory: Path
    created_at: int
    revision: str
    database: str


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def utc_iso(epoch_ms: int) -> str:
    return datetime.fromtimestamp(epoch_ms / 1000, tz=UTC).isoformat().replace('+00:00', 'Z')


def file_digest(path: Path) -> tuple[int, str]:
    import hashlib

    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as handle:
        while True:
            data = handle.read(_DIGEST_CHUNK)
            if not data:
                break
            size += len(data)
            digest.update(data)
    return size, digest.hexdigest()


def new_staging_dir(root: Path) -> tuple[Path, Path]:
    """Create (and return) a hidden staging dir plus its final destination name."""
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')
    token = secrets.token_hex(3)
    final = root / f'{stamp}-{token}'
    staging = root / f'.{final.name}.tmp-{secrets.token_hex(3)}'
    staging.mkdir()
    return staging, final


def publish(staging: Path, destination: Path) -> None:
    if destination.exists():
        raise BackupManifestError(f'备份目标已存在：{destination.name}')
    os.replace(staging, destination)


def artifact_entry(
    name: str,
    kind: str,
    result: EncryptionResult,
    *,
    extra: dict | None = None,
) -> dict:
    if not name or '/' in name or '\\' in name or name in ('.', '..'):
        raise BackupManifestError(f'非法备份产物名：{name!r}')
    entry = {
        'name': name,
        'kind': kind,
        'encryptor': result.encryptor,
        'encrypted': True,
        'plaintextBytes': result.plaintext_bytes,
        'plaintextSha256': result.plaintext_sha256,
        'storedBytes': result.stored_bytes,
        'storedSha256': result.stored_sha256,
    }
    if extra:
        entry.update(extra)
    return entry


def build_manifest(
    *,
    created_at: int,
    code_head: str,
    database_revision: str | None,
    encryptor: str,
    database: str,
    database_host: str,
    encryption_active_version: str,
    retention_days: int,
    artifacts: list[dict],
    skipped: list[dict],
) -> dict:
    return {
        'schemaVersion': SCHEMA_VERSION,
        'kind': KIND,
        'createdAt': created_at,
        'createdAtIso': utc_iso(created_at),
        'host': platform.node(),
        'alembicRevision': code_head,
        'databaseRevision': database_revision,
        'encryptor': encryptor,
        'source': {
            'database': database,
            'databaseHost': database_host,
        },
        # The manifest contract keeps the historical key name so existing readers and
        # old manifests stay compatible; the value is the version that actually encrypted
        # new writes (``encryption_active_version``), not the legacy label.
        'settings': {
            'encryptionKeyVersion': encryption_active_version,
            'retentionDays': retention_days,
        },
        'artifacts': artifacts,
        'skipped': skipped,
    }


def write_manifest(directory: Path, manifest: dict) -> None:
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + '\n'
    (directory / MANIFEST_NAME).write_text(text, encoding='utf-8', newline='\n')


def read_manifest(directory: Path) -> dict:
    path = directory / MANIFEST_NAME
    if not path.is_file():
        raise BackupManifestError(f'目录不是本工具生成的备份（缺少 {MANIFEST_NAME}）：{directory}')
    try:
        manifest = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise BackupManifestError(f'{MANIFEST_NAME} 无法解析：{directory}') from exc
    if not isinstance(manifest, dict) or manifest.get('kind') != KIND:
        raise BackupManifestError(f'备份类型不匹配：{directory}')
    required = {'schemaVersion', 'createdAt', 'alembicRevision', 'artifacts'}
    if not required.issubset(manifest) or not isinstance(manifest['artifacts'], list):
        raise BackupManifestError(f'{MANIFEST_NAME} 结构不完整：{directory}')
    for entry in manifest['artifacts']:
        if not isinstance(entry, dict) or not entry.get('name'):
            raise BackupManifestError(f'{MANIFEST_NAME} 产物条目无效：{directory}')
        if '/' in entry['name'] or '\\' in entry['name']:
            raise BackupManifestError(f'{MANIFEST_NAME} 产物名包含路径：{directory}')
    return manifest


def manifest_info(directory: Path) -> ManifestInfo:
    manifest = read_manifest(directory)
    source = manifest.get('source') or {}
    return ManifestInfo(
        directory=directory,
        created_at=int(manifest.get('createdAt') or 0),
        revision=str(manifest.get('alembicRevision') or ''),
        database=str(source.get('database') or ''),
    )


def backup_directories(root: Path) -> list[Path]:
    """Return only directories that carry our manifest, newest last."""
    if not root.is_dir():
        return []
    found: list[Path] = []
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        if (child / MANIFEST_NAME).is_file():
            found.append(child)
    found.sort(key=lambda path: (path / MANIFEST_NAME).stat().st_mtime)
    return found


def latest_backup(root: Path) -> Path:
    directories = backup_directories(root)
    if not directories:
        raise BackupManifestError(f'没有可用的备份目录：{root}')
    info = sorted(
        (manifest_info(directory) for directory in directories),
        key=lambda item: item.created_at,
    )
    return info[-1].directory


def remove_tree(directory: Path, root: Path) -> None:
    """Delete one backup directory, refusing anything outside ``root``."""
    root_resolved = root.resolve()
    target = directory.resolve()
    if target == root_resolved or root_resolved not in target.parents:
        raise BackupManifestError(f'拒绝删除备份根之外的目录：{directory.name}')
    shutil.rmtree(target)


__all__ = [
    'KIND',
    'MANIFEST_NAME',
    'SCHEMA_VERSION',
    'BackupManifestError',
    'ManifestInfo',
    'artifact_entry',
    'backup_directories',
    'build_manifest',
    'file_digest',
    'latest_backup',
    'manifest_info',
    'new_staging_dir',
    'now_ms',
    'publish',
    'read_manifest',
    'remove_tree',
    'utc_iso',
    'write_manifest',
]