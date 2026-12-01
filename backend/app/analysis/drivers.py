"""Datasource connection specs and URL building.

Only PostgreSQL is a production driver in phase one (``psycopg`` is installed). MySQL,
Oracle and SQL Server raise ``ANALYSIS_DRIVER_UNSUPPORTED`` instead of pretending to work.
SQLite is wired for automated tests of the real execution path and is never accepted from
an API payload.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from app.api.errors import PlatformError

SUPPORTED_DB_TYPES = frozenset({'POSTGRESQL', 'SQLITE'})


@dataclass(frozen=True)
class ConnectionSpec:
    db_type: str
    host: str = ''
    port: int | None = None
    database: str = ''
    username: str = ''
    password: str = ''
    schema: str = ''
    url: str = ''


def _quote(value: str) -> str:
    return quote_plus(value or '')


def build_url(spec: ConnectionSpec, *, connect_timeout: float = 5) -> str:
    db_type = (spec.db_type or '').strip().upper()
    if db_type == 'SQLITE':
        raw = (spec.url or spec.database or '').strip()
        if not raw:
            raise PlatformError('ANALYSIS_DRIVER_UNSUPPORTED', '未配置 SQLite 数据库路径', 400)
        if raw.startswith('sqlite'):
            return raw
        return f'sqlite+aiosqlite:///{Path(raw).expanduser().resolve().as_posix()}'
    if db_type == 'POSTGRESQL':
        if spec.url.strip():
            return spec.url.strip()
        auth = ''
        if spec.username:
            auth = _quote(spec.username)
            if spec.password:
                auth += f':{_quote(spec.password)}'
            auth += '@'
        port = f':{spec.port}' if spec.port else ''
        database = _quote(spec.database)
        timeout = max(1, math.ceil(connect_timeout))
        query = f'?connect_timeout={timeout}'
        return f'postgresql+psycopg://{auth}{spec.host}{port}/{database}{query}'
    raise PlatformError(
        'ANALYSIS_DRIVER_UNSUPPORTED',
        f'暂不支持的数据源类型：{spec.db_type}',
        400,
    )


def ensure_supported(db_type: str) -> str:
    value = (db_type or '').strip().upper()
    if value not in SUPPORTED_DB_TYPES:
        raise PlatformError(
            'ANALYSIS_DRIVER_UNSUPPORTED',
            f'暂不支持的数据源类型：{db_type}',
            400,
        )
    return value
