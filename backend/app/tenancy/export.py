"""Reproducible NDJSON export of one tenant (SaaS Wave 5-B).

The format is deliberately dumb: one JSON object per line, keys sorted, no whitespace,
LF newlines, UTF-8. The first line is a manifest; every following line is one row tagged
with its table name. Two exports of unchanged data differ only in ``generatedAt``.

Rows are always filtered by ``organization_id`` even when the caller has bypassed ORM
tenant filtering, and the export session is opened with only the target organization in
context. Nothing outside that organization is queried.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable
from typing import Any

from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import now_ms
from app.backup.alembic import alembic_head
from app.db import Base, Database
from app.settings import Settings
from app.tenancy.pii import redact_row, redacted_columns

SCHEMA_VERSION = 2
# Read from the checked-in migration scripts at import time; a hand-written string went
# stale (``'0033'`` while head was ``0035``) and made manifests claim the wrong revision.
# The resolved head also confirms M1's and M3's migrations share one linear chain.
ALEMBIC_REVISION = alembic_head()
EXPORT_MEDIA_TYPE = 'application/x-ndjson; charset=utf-8'

# Only these columns leave the database for the credentials table. The ciphertext itself
# is classified SECRET and additionally never projected.
PROJECTIONS: dict[str, tuple[str, ...]] = {
    'credentials': ('id', 'purpose', 'key_version', 'create_time'),
}


def _json(value: Any) -> Any:
    # Numeric columns (Numeric/Decimal) are not JSON-native. Their string form is stable
    # across SQLite and PostgreSQL and preserves exact scale, which matters for money.
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value)


def line(payload: dict) -> str:
    return json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(',', ':'), default=_json,
    ) + '\n'


def _exportable(table: Table) -> bool:
    return table.name == 'organizations' or 'organization_id' in table.c


def export_tables() -> list[Table]:
    """Fixed export order: the organization row first, then FK-topological order.

    ``metadata.sorted_tables`` is deterministic for a given metadata object, so the order
    is stable across processes. Global tables (accounts, plans, ...) are omitted: they
    are not tenant data and including them would leak identities from other tenants.
    """
    ordered = [table for table in Base.metadata.sorted_tables if _exportable(table)]
    organization = Base.metadata.tables['organizations']
    return [organization] + [table for table in ordered if table is not organization]


def _where(table: Table, organization_id: str):
    if 'organization_id' in table.c:
        return table.c.organization_id == organization_id
    return table.c.id == organization_id


def _selected(table: Table):
    projection = PROJECTIONS.get(table.name)
    if projection:
        return [table.c[column] for column in projection]
    return [table]


async def count_rows(db: AsyncSession, table: Table, organization_id: str) -> int:
    statement = select(func.count()).select_from(table).where(_where(table, organization_id))
    return int(await db.scalar(statement) or 0)


async def iter_rows(
    db: AsyncSession,
    table: Table,
    organization_id: str,
    *,
    chunk_rows: int,
    max_rows: int,
) -> AsyncIterator[dict]:
    """Yield up to ``max_rows`` rows in primary-key order, one bounded page at a time."""
    projection = PROJECTIONS.get(table.name)
    where = _where(table, organization_id)
    order = [column for column in table.primary_key.columns]
    emitted = 0
    offset = 0
    while emitted < max_rows:
        take = min(max(chunk_rows, 1), max_rows - emitted)
        columns = [table.c[column] for column in projection] if projection else [table]
        statement = select(*columns).where(where).limit(take).offset(offset)
        if order:
            statement = statement.order_by(*order)
        rows = (await db.execute(statement)).all()
        if not rows:
            return
        for row in rows:
            emitted += 1
            yield redact_row(table.name, dict(row._mapping))
        if len(rows) < take:
            return
        offset += len(rows)


async def export_stream(
    settings: Settings,
    database: Database,
    organization_id: str,
) -> AsyncIterator[str]:
    """Stream a manifest followed by tagged rows for one organization."""
    tables = export_tables()
    chunk_rows = settings.tenant_export_chunk_rows
    max_rows = settings.tenant_export_max_rows
    async with database.sessions() as db:
        counts = []
        truncated_tables = []
        for table in tables:
            total = await count_rows(db, table, organization_id)
            exported = min(total, max_rows)
            counts.append({'name': table.name, 'count': total, 'exported': exported})
            if exported < total:
                truncated_tables.append(table.name)
        manifest = {
            'type': 'manifest',
            'schemaVersion': SCHEMA_VERSION,
            'organizationId': organization_id,
            'generatedAt': now_ms(),
            'alembicRevision': ALEMBIC_REVISION,
            'tables': counts,
            'redactedColumns': redacted_columns(),
            'maxRows': max_rows,
            'truncated': bool(truncated_tables),
            'truncatedTables': truncated_tables,
        }
        if truncated_tables:
            # Never silently drop rows: the total is in ``count`` and the cap is explicit.
            manifest['warnings'] = [
                f"table '{name}' has {next(item['count'] for item in counts if item['name'] == name)}"
                f" rows but only {max_rows} were exported"
                for name in truncated_tables
            ]
        yield line(manifest)
        for table in tables:
            async for row in iter_rows(
                db, table, organization_id,
                chunk_rows=chunk_rows, max_rows=max_rows,
            ):
                yield line({'type': 'table', 'table': table.name, 'row': row})


def table_names() -> Iterable[str]:
    return (table.name for table in export_tables())


__all__ = [
    'ALEMBIC_REVISION',
    'EXPORT_MEDIA_TYPE',
    'SCHEMA_VERSION',
    'count_rows',
    'export_stream',
    'export_tables',
    'iter_rows',
    'line',
    'table_names',
]