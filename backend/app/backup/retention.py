"""Prune old deployment backups by the timestamp recorded in their manifest.

Only directories that contain a valid ``manifest.json`` written by this tool are eligible:
anything else under the backup root (restored copies, operator notes, an unrelated
directory) is left untouched. Symlinks are never followed. ``dry_run`` reports the same
decisions without deleting.

The clock is injectable so the age behaviour can be tested without waiting days.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from app.backup.manifest import BackupManifestError, backup_directories, manifest_info, remove_tree


class RetentionError(RuntimeError):
    """The retention request itself is invalid (not a per-entry skipping problem)."""


@dataclass
class RetentionEntry:
    directory: Path
    created_at: int
    action: str  # kept | removed | would-remove | skipped
    reason: str = ''
    bytes: int = 0


@dataclass
class RetentionResult:
    root: Path
    retention_days: int
    cutoff_ms: int
    dry_run: bool
    entries: list[RetentionEntry] = field(default_factory=list)

    @property
    def removed(self) -> list[RetentionEntry]:
        return [entry for entry in self.entries if entry.action == 'removed']

    @property
    def would_remove(self) -> list[RetentionEntry]:
        return [entry for entry in self.entries if entry.action == 'would-remove']

    @property
    def freed_bytes(self) -> int:
        return sum(entry.bytes for entry in self.removed)


def _tree_bytes(directory: Path) -> int:
    total = 0
    for path in directory.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            total += path.stat().st_size
        except OSError:
            continue
    return total


def prune_backups(
    root: Path,
    retention_days: int,
    *,
    dry_run: bool = False,
    now_ms: int | None = None,
) -> RetentionResult:
    if not isinstance(retention_days, int) or retention_days < 1:
        raise RetentionError('retention_days 必须至少为 1（避免误删全部备份）')
    now = int(now_ms) if now_ms is not None else time.time_ns() // 1_000_000
    cutoff = now - retention_days * 86_400_000
    result = RetentionResult(
        root=root, retention_days=retention_days, cutoff_ms=cutoff, dry_run=dry_run,
    )
    for directory in backup_directories(root):
        try:
            info = manifest_info(directory)
        except BackupManifestError as exc:
            result.entries.append(
                RetentionEntry(directory, 0, 'skipped', f'manifest 无效：{exc.args[0]}'),
            )
            continue
        size = _tree_bytes(directory)
        if info.created_at > cutoff:
            result.entries.append(
                RetentionEntry(
                    directory, info.created_at, 'kept',
                    f'未超过 {retention_days} 天', size,
                ),
            )
            continue
        if dry_run:
            result.entries.append(
                RetentionEntry(directory, info.created_at, 'would-remove', 'dry-run', size),
            )
            continue
        try:
            remove_tree(directory, root)
        except (BackupManifestError, OSError) as exc:
            result.entries.append(
                RetentionEntry(directory, info.created_at, 'skipped', f'删除失败：{exc}', size),
            )
            continue
        result.entries.append(RetentionEntry(directory, info.created_at, 'removed', '', size))
    return result


__all__ = ['RetentionEntry', 'RetentionError', 'RetentionResult', 'prune_backups']