"""Batch re-encryption of stored secrets onto another key-ring version.

After adding a new key to ``LANGNEXA_ENCRYPTION_KEYS`` and pointing
``LANGNEXA_ENCRYPTION_ACTIVE_VERSION`` at it, new writes use the new key but old rows still
carry the previous version. This command walks every secret-bearing column and re-encrypts
rows whose version matches ``--from`` onto ``--to``::

    python -m app.tenancy.rekey --from v1 --to v2 --dry-run
    python -m app.tenancy.rekey --from v1 --to v2 --batch 200

Covered columns:

* ``credentials.ciphertext`` / ``credentials.key_version``
* ``aigc_query_review.bind_params_ciphertext`` / ``bind_params_key_version``
* ``aigc_content_check.payload_ciphertext`` / ``payload_key_version``

Properties required of a rotation tool:

* **idempotent and resumable** — only rows still on ``--from`` are selected, so a re-run
  after a crash or a completed run does no work;
* **batched** — each batch commits on its own, bounding transaction size and lock time;
* **verified** — a sample of every batch is decrypted with the *new* key before the batch
  is considered done;
* **value-free output** — the JSON audit record contains counts and version labels only.
  Keys, plaintext and ciphertext are never printed;
* **dry-run safe** — ``--dry-run`` counts affected rows and changes nothing.

Rows whose ciphertext cannot be decrypted with the ``--from`` key (wrong version, corrupt
data) are left untouched and counted as failures; the process exits non-zero so an operator
inspects them before dropping the old key. Cross-tenant access uses an explicit
``tenant_bypass`` scope, matching the other platform CLIs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass, field

from cryptography.fernet import InvalidToken
from sqlalchemy import func, select

from app.analysis.entities import QueryReview
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential
from app.db import Database
from app.governance.entities import ContentCheck
from app.settings import Settings
from app.tenancy.context import tenant_bypass


@dataclass(frozen=True)
class _TableSpec:
    name: str
    model: type
    ciphertext_column: str
    version_column: str


TABLES: tuple[_TableSpec, ...] = (
    _TableSpec('credentials', Credential, 'ciphertext', 'key_version'),
    _TableSpec(
        'aigc_query_review', QueryReview,
        'bind_params_ciphertext', 'bind_params_key_version',
    ),
    _TableSpec(
        'aigc_content_check', ContentCheck,
        'payload_ciphertext', 'payload_key_version',
    ),
)


@dataclass
class RekeyReport:
    from_version: str = ''
    to_version: str = ''
    dry_run: bool = False
    tables: dict[str, dict[str, int]] = field(default_factory=dict)
    verified: int = 0
    failed: int = 0

    def table(self, name: str) -> dict[str, int]:
        return self.tables.setdefault(
            name, {'affected': 0, 'updated': 0, 'failed': 0},
        )

    def as_dict(self) -> dict:
        return {
            'fromVersion': self.from_version,
            'toVersion': self.to_version,
            'dryRun': self.dry_run,
            'tables': self.tables,
            'verified': self.verified,
            'failed': self.failed,
        }


def _columns(spec: _TableSpec):
    model = spec.model
    return getattr(model, spec.ciphertext_column), getattr(model, spec.version_column)


async def _count(settings: Settings, database: Database, spec: _TableSpec, version: str) -> int:
    ciphertext, version_column = _columns(spec)
    async with database.sessions() as db:
        return int(await db.scalar(
            select(func.count()).select_from(spec.model).where(
                version_column == version, ciphertext.is_not(None),
            )
        ) or 0)


async def _rekey_table(
    settings: Settings,
    database: Database,
    spec: _TableSpec,
    *,
    from_version: str,
    to_version: str,
    batch_size: int,
    report: RekeyReport,
) -> None:
    ciphertext_column, version_column = _columns(spec)
    stats = report.table(spec.name)
    service = CredentialService(settings)
    last_id = ''
    while True:
        async with database.sessions.begin() as db:
            rows = list(await db.scalars(
                select(spec.model).where(
                    version_column == from_version,
                    ciphertext_column.is_not(None),
                    spec.model.id > last_id,
                ).order_by(spec.model.id).limit(batch_size)
            ))
            if not rows:
                break
            stats['affected'] += len(rows)
            for row in rows:
                last_id = row.id
                ciphertext = getattr(row, spec.ciphertext_column)
                try:
                    plaintext = service.decrypt(
                        EncryptedSecret(ciphertext, from_version),
                    )
                except ValueError:
                    stats['failed'] += 1
                    report.failed += 1
                    continue
                try:
                    encrypted = service.encrypt(plaintext, version=to_version)
                except ValueError:
                    stats['failed'] += 1
                    report.failed += 1
                    continue
                setattr(row, spec.ciphertext_column, encrypted.ciphertext)
                setattr(row, spec.version_column, encrypted.key_version)
                stats['updated'] += 1
            await db.flush()
            # Sample-verify with the target key itself, not via decrypt() (which would
            # select by the row's version and therefore prove less).
            target = service.ciphers[to_version]
            for row in rows[:3]:
                if getattr(row, spec.version_column) != to_version:
                    continue
                try:
                    target.decrypt(getattr(row, spec.ciphertext_column).encode())
                except (InvalidToken, ValueError, UnicodeError):
                    stats['failed'] += 1
                    report.failed += 1
                else:
                    report.verified += 1


async def rekey_secrets(
    settings: Settings,
    database: Database,
    *,
    from_version: str,
    to_version: str,
    batch_size: int = 200,
    dry_run: bool = False,
) -> RekeyReport:
    """Re-encrypt every row on ``from_version`` onto ``to_version``; value-free report."""
    if from_version == to_version:
        raise ValueError('--from 与 --to 不能相同')
    ring = settings.encryption_key_ring
    for label, version in (('--from', from_version), ('--to', to_version)):
        if version not in ring:
            raise ValueError(f'{label} 指定的密钥版本不在当前密钥环中：{version}')
    report = RekeyReport(
        from_version=from_version, to_version=to_version, dry_run=dry_run,
    )
    with tenant_bypass('tenancy.rekey: re-encrypt stored secrets across tenants'):
        for spec in TABLES:
            if dry_run:
                report.table(spec.name)['affected'] = await _count(
                    settings, database, spec, from_version,
                )
                continue
            await _rekey_table(
                settings, database, spec,
                from_version=from_version, to_version=to_version,
                batch_size=batch_size, report=report,
            )
    return report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m app.tenancy.rekey',
        description='把存量密文批量重加密到另一个密钥版本（幂等，只输出计数）',
    )
    parser.add_argument('--from', dest='from_version', required=True, metavar='vN')
    parser.add_argument('--to', dest='to_version', required=True, metavar='vM')
    parser.add_argument(
        '--dry-run', action='store_true', help='只统计受影响行数，不修改任何数据',
    )
    parser.add_argument('--batch', type=int, default=200, metavar='N')
    return parser


async def _main_async(
    args: argparse.Namespace, settings: Settings, database: Database,
) -> int:
    try:
        report = await rekey_secrets(
            settings, database,
            from_version=args.from_version, to_version=args.to_version,
            batch_size=args.batch, dry_run=args.dry_run,
        )
    finally:
        await database.close()
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    if report.failed:
        print(
            f'ERROR REKEY_INCOMPLETE: {report.failed} 行未能重加密，需人工检查后重跑',
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.batch < 1 or args.batch > 10_000:
        parser.error('--batch 必须在 1..10000 之间')
    settings = Settings()
    database = Database(settings)
    try:
        return asyncio.run(_main_async(args, settings, database))
    except ValueError as exc:
        # Key-ring/version errors only ever name versions, never key material.
        print(f'ERROR REKEY_CONFIG: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':  # pragma: no cover - CLI entry point
    raise SystemExit(main())


__all__ = ['RekeyReport', 'main', 'rekey_secrets']
