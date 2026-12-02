"""Datasource connection specs, URL building and optional driver availability.

PostgreSQL and SQLite are guaranteed drivers. MySQL, Oracle and SQL Server are supported
by the execution path but their DBAPI drivers are optional installs (``asyncmy``,
``oracledb``, ``aioodbc``); when the declared driver is absent the API returns an explicit
``ANALYSIS_DRIVER_UNAVAILABLE`` instead of a failed connection or a silent fallback.
"""

from __future__ import annotations

import importlib.util
import math
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_plus

from app.api.errors import PlatformError

SUPPORTED_DB_TYPES = frozenset({'POSTGRESQL', 'MYSQL', 'ORACLE', 'SQLSERVER', 'SQLITE'})
DRIVER_MODULES: dict[str, str] = {
    'MYSQL': 'asyncmy',
    'ORACLE': 'oracledb',
    'SQLSERVER': 'aioodbc',
}
DRIVER_INSTALL_HINTS: dict[str, str] = {
    'MYSQL': 'uv add asyncmy',
    'ORACLE': 'uv add oracledb',
    'SQLSERVER': 'uv add aioodbc  # 另需系统安装 unixODBC 与 ODBC Driver 18 for SQL Server',
}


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


def _auth(spec: ConnectionSpec) -> str:
    if not spec.username:
        return ''
    auth = _quote(spec.username)
    if spec.password:
        auth += f':{_quote(spec.password)}'
    return auth + '@'


def _timeout_seconds(connect_timeout: float) -> int:
    return max(1, math.ceil(connect_timeout))


def ensure_driver_installed(db_type: str) -> None:
    module = DRIVER_MODULES.get((db_type or '').strip().upper())
    if module is None:
        return
    if importlib.util.find_spec(module) is None:
        raise PlatformError(
            'ANALYSIS_DRIVER_UNAVAILABLE',
            f'数据源驱动 {module} 未安装；请运行 {DRIVER_INSTALL_HINTS[db_type]}',
            503,
        )


def build_url(spec: ConnectionSpec, *, connect_timeout: float = 5) -> str:
    db_type = (spec.db_type or '').strip().upper()
    if db_type == 'SQLITE':
        raw = (spec.url or spec.database or '').strip()
        if not raw:
            raise PlatformError('ANALYSIS_DRIVER_UNSUPPORTED', '未配置 SQLite 数据库路径', 400)
        if raw.startswith('sqlite'):
            return raw
        return f'sqlite+aiosqlite:///{Path(raw).expanduser().resolve().as_posix()}'
    if spec.url.strip() and db_type in SUPPORTED_DB_TYPES:
        return spec.url.strip()
    timeout = _timeout_seconds(connect_timeout)
    if db_type == 'POSTGRESQL':
        port = f':{spec.port}' if spec.port else ''
        return (
            f'postgresql+psycopg://{_auth(spec)}{spec.host}{port}/{_quote(spec.database)}'
            f'?connect_timeout={timeout}'
        )
    if db_type == 'MYSQL':
        port = f':{spec.port}' if spec.port else ''
        return (
            f'mysql+asyncmy://{_auth(spec)}{spec.host}{port}/{_quote(spec.database)}'
            f'?charset=utf8mb4&connect_timeout={timeout}'
        )
    if db_type == 'ORACLE':
        port = spec.port or 1521
        return (
            f'oracle+oracledb://{_auth(spec)}{spec.host}:{port}/'
            f'?service_name={_quote(spec.database)}'
        )
    if db_type == 'SQLSERVER':
        port = spec.port or 1433
        return (
            f'mssql+aioodbc://{_auth(spec)}{spec.host}:{port}/{_quote(spec.database)}'
            f'?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes'
            f'&timeout={timeout}'
        )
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
