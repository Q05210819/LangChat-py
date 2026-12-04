"""Read-only SQL execution against a business datasource.

Every query gets a fresh pooled-less engine and a read-only transaction, so a statement
that slipped past the AST policy still cannot write. Result sets are capped (default
1,000 rows) and the truncation flag is reported to the UI. Error messages never include
the SQL or driver text, because both can contain credentials or internal schema names.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Callable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.analysis.drivers import (
    ConnectionSpec,
    build_url,
    ensure_driver_installed,
    ensure_supported,
)
from app.analysis.sql_policy import validate_readonly_sql
from app.api.errors import PlatformError
from app.settings import Settings

logger = logging.getLogger(__name__)

_TYPE_PATTERN = re.compile(
    r'^\s*([A-Za-z][A-Za-z0-9_ ]*?)\s*(?:\(\s*(\d+)(?:\s*,\s*\d+)?\s*\))?\s*$',
)


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool


def normalize_type(raw: str) -> tuple[str, int | None]:
    match = _TYPE_PATTERN.match(raw or '')
    if not match:
        return ((raw or '').strip().upper() or 'UNKNOWN', None)
    name = match.group(1).strip().upper()
    size = int(match.group(2)) if match.group(2) else None
    return (name, size)


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode('ascii')
    return str(value)


def _inspect_tables(sync_connection) -> list[dict[str, Any]]:
    inspector = sa.inspect(sync_connection)
    tables: list[dict[str, Any]] = []
    for name in inspector.get_table_names():
        try:
            comment = (inspector.get_table_comment(name) or {}).get('text') or ''
        except (NotImplementedError, SQLAlchemyError):
            comment = ''
        try:
            primary = set(
                (inspector.get_pk_constraint(name) or {}).get('constrained_columns') or [],
            )
        except (NotImplementedError, SQLAlchemyError):
            primary = set()
        columns = []
        for column in inspector.get_columns(name):
            type_name, size = normalize_type(str(column.get('type') or ''))
            is_primary = column['name'] in primary
            columns.append({
                'name': column['name'],
                'type': type_name,
                'size': size,
                'comment': column.get('comment') or '',
                'primaryKey': is_primary,
                # SQLite reports implicit INTEGER PRIMARY KEY columns as nullable; a
                # primary key can never be NULL, so normalize the flag across drivers.
                'nullable': bool(column.get('nullable', True)) and not is_primary,
            })
        tables.append({'tableName': name, 'tableComment': comment, 'columns': columns})
    return tables


class SqlExecutor:
    def __init__(
        self, settings: Settings,
        engine_factory: Callable[[ConnectionSpec], AsyncEngine] | None = None,
    ):
        self.settings = settings
        self.engine_factory = engine_factory or self._default_engine

    def _default_engine(self, spec: ConnectionSpec) -> AsyncEngine:
        db_type = ensure_supported(spec.db_type)
        ensure_driver_installed(db_type)
        url = build_url(spec, connect_timeout=self.settings.analysis_connect_timeout_seconds)
        return create_async_engine(url, poolclass=NullPool)

    def _engine(self, spec: ConnectionSpec) -> AsyncEngine:
        ensure_supported(spec.db_type)
        return self.engine_factory(spec)

    async def test_connection(self, spec: ConnectionSpec) -> bool:
        engine = self._engine(spec)
        try:
            async with asyncio.timeout(self.settings.analysis_connect_timeout_seconds):
                async with engine.connect() as connection:
                    await connection.execute(sa.text('SELECT 1'))
            return True
        except TimeoutError as exc:
            raise PlatformError('ANALYSIS_CONNECT_FAILED', '数据源连接超时', 502) from exc
        except PlatformError:
            raise
        except (SQLAlchemyError, OSError) as exc:
            logger.warning('datasource connection failed (%s)', type(exc).__name__)
            raise PlatformError('ANALYSIS_CONNECT_FAILED', '数据源连接失败', 502) from exc
        finally:
            await engine.dispose()

    async def introspect(self, spec: ConnectionSpec) -> list[dict[str, Any]]:
        engine = self._engine(spec)
        try:
            async with asyncio.timeout(self.settings.analysis_query_timeout_seconds):
                async with engine.connect() as connection:
                    return await connection.run_sync(_inspect_tables)
        except TimeoutError as exc:
            raise PlatformError('ANALYSIS_INTROSPECT_FAILED', '表结构读取超时', 502) from exc
        except PlatformError:
            raise
        except (SQLAlchemyError, OSError) as exc:
            logger.warning('datasource introspection failed (%s)', type(exc).__name__)
            raise PlatformError('ANALYSIS_INTROSPECT_FAILED', '表结构读取失败', 502) from exc
        finally:
            await engine.dispose()

    async def _readonly(self, connection, spec: ConnectionSpec) -> None:
        db_type = (spec.db_type or '').upper()
        millis = int(self.settings.analysis_query_timeout_seconds * 1000)
        if db_type == 'POSTGRESQL':
            await connection.execute(sa.text('SET TRANSACTION READ ONLY'))
            await connection.execute(sa.text(f'SET LOCAL statement_timeout = {millis}'))
        elif db_type == 'MYSQL':
            # MySQL has no per-statement read-only mode for all statements; the session
            # read-only flag plus the AST policy keep writes out.
            await connection.execute(sa.text('SET SESSION TRANSACTION READ ONLY'))
            await connection.execute(sa.text(f'SET SESSION MAX_EXECUTION_TIME = {millis}'))
        elif db_type == 'ORACLE':
            await connection.execute(sa.text('SET TRANSACTION READ ONLY'))
            # Oracle has no session-level statement timeout; the client-side asyncio
            # timeout in execute() is the bound for a runaway query.
        elif db_type == 'SQLSERVER':
            # SQL Server has no read-only transaction mode; the AST policy is the primary
            # guard and a read-only login is recommended in deploy/optional-services.md.
            await connection.execute(sa.text(f'SET LOCK_TIMEOUT {millis}'))
        elif db_type == 'SQLITE':
            await connection.execute(sa.text('PRAGMA query_only = ON'))

    async def execute(
        self,
        spec: ConnectionSpec,
        sql: str,
        *,
        allowed_tables: set[str] | frozenset[str],
        allowed_schemas: set[str] | frozenset[str] | None = None,
        max_rows: int | None = None,
        params: dict[str, Any] | None = None,
    ) -> QueryResult:
        validate_readonly_sql(
            sql, db_type=spec.db_type, allowed_tables=allowed_tables,
            allowed_schemas=allowed_schemas,
        )
        limit = max_rows or self.settings.analysis_max_rows
        engine = self._engine(spec)
        try:
            async with asyncio.timeout(self.settings.analysis_query_timeout_seconds):
                async with engine.connect() as connection:
                    await self._readonly(connection, spec)
                    result = await connection.execute(sa.text(sql), params or {})
                    columns = list(result.keys())
                    rows = result.mappings().fetchmany(limit + 1)
            truncated = len(rows) > limit
            selected = rows[:limit]
            return QueryResult(
                columns=columns,
                rows=[{key: json_safe(value) for key, value in row.items()} for row in selected],
                row_count=len(selected),
                truncated=truncated,
            )
        except TimeoutError as exc:
            raise PlatformError('ANALYSIS_QUERY_TIMEOUT', '查询超时', 504) from exc
        except PlatformError:
            raise
        except (SQLAlchemyError, OSError) as exc:
            logger.warning('datasource query failed (%s)', type(exc).__name__)
            raise PlatformError('ANALYSIS_QUERY_FAILED', '查询执行失败', 502) from exc
        finally:
            await engine.dispose()
