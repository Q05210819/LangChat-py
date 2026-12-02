"""Dialect URL building, optional driver availability and read-only guards.

No database is contacted: URL building is pure, driver availability is monkeypatched, and
read-only statements are asserted against a recording fake connection.
"""

import pytest

from app.analysis.drivers import (
    DRIVER_MODULES,
    ConnectionSpec,
    build_url,
    ensure_driver_installed,
    ensure_supported,
)
from app.analysis.executor import SqlExecutor
from app.analysis.sql_policy import validate_readonly_sql
from app.api.errors import PlatformError
from app.settings import Settings


def settings() -> Settings:
    return Settings(database_url='sqlite+aiosqlite:///:memory:')


def test_mysql_url_escapes_credentials_and_sets_charset_and_timeout():
    spec = ConnectionSpec(
        db_type='MYSQL', host='db.local', port=3307, database='shop',
        username='app', password='p@ss:w/ord',
    )
    assert build_url(spec, connect_timeout=5) == (
        'mysql+asyncmy://app:p%40ss%3Aw%2Ford@db.local:3307/shop'
        '?charset=utf8mb4&connect_timeout=5'
    )


def test_oracle_url_uses_service_name_and_default_port():
    spec = ConnectionSpec(
        db_type='ORACLE', host='oracle.local', database='ORCLPDB1',
        username='reader', password='secret',
    )
    assert build_url(spec) == (
        'oracle+oracledb://reader:secret@oracle.local:1521/?service_name=ORCLPDB1'
    )


def test_sqlserver_url_selects_odbc_driver_18_and_trusts_local_certificate():
    spec = ConnectionSpec(
        db_type='SQLSERVER', host='mssql.local', database='warehouse',
        username='reader', password='secret',
    )
    assert build_url(spec, connect_timeout=5) == (
        'mssql+aioodbc://reader:secret@mssql.local:1433/warehouse'
        '?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes&timeout=5'
    )


def test_unknown_database_type_is_rejected_not_silently_mapped():
    with pytest.raises(PlatformError) as error:
        ensure_supported('MONGODB')
    assert error.value.code == 'ANALYSIS_DRIVER_UNSUPPORTED'
    assert error.value.http_status == 400


@pytest.mark.parametrize('db_type', ['MYSQL', 'ORACLE', 'SQLSERVER'])
def test_missing_optional_driver_reports_install_hint(monkeypatch, db_type):
    monkeypatch.setattr('app.analysis.drivers.importlib.util.find_spec', lambda name: None)
    with pytest.raises(PlatformError) as error:
        ensure_driver_installed(db_type)

    assert error.value.code == 'ANALYSIS_DRIVER_UNAVAILABLE'
    assert error.value.http_status == 503
    assert DRIVER_MODULES[db_type] in error.value.message


def test_executor_refuses_to_build_a_missing_driver_engine(monkeypatch):
    monkeypatch.setattr('app.analysis.drivers.importlib.util.find_spec', lambda name: None)
    executor = SqlExecutor(settings())
    spec = ConnectionSpec(
        db_type='MYSQL', host='db.local', database='shop', username='app', password='secret',
    )
    with pytest.raises(PlatformError) as error:
        executor._default_engine(spec)

    assert error.value.code == 'ANALYSIS_DRIVER_UNAVAILABLE'


class RecordingConnection:
    def __init__(self):
        self.statements: list[str] = []

    async def execute(self, statement):
        self.statements.append(str(statement))


@pytest.mark.parametrize(('db_type', 'expected'), [
    ('POSTGRESQL', ['SET TRANSACTION READ ONLY', 'SET LOCAL statement_timeout']),
    ('MYSQL', ['SET SESSION TRANSACTION READ ONLY', 'MAX_EXECUTION_TIME']),
    ('ORACLE', ['SET TRANSACTION READ ONLY']),
    ('SQLSERVER', ['SET LOCK_TIMEOUT']),
    ('SQLITE', ['PRAGMA query_only = ON']),
])
async def test_readonly_guards_are_dialect_specific(db_type, expected):
    connection = RecordingConnection()
    await SqlExecutor(settings())._readonly(
        connection, ConnectionSpec(db_type=db_type),
    )

    joined = ' | '.join(connection.statements)
    for fragment in expected:
        assert fragment in joined


@pytest.mark.parametrize('db_type', ['MYSQL', 'POSTGRESQL', 'ORACLE', 'SQLSERVER'])
def test_select_policy_parses_each_production_dialect_and_rejects_writes(db_type):
    validate_readonly_sql(
        'SELECT id, name FROM orders WHERE id = 1',
        db_type=db_type, allowed_tables={'orders'},
    )
    with pytest.raises(PlatformError) as error:
        validate_readonly_sql(
            'DELETE FROM orders', db_type=db_type, allowed_tables={'orders'},
        )
    assert error.value.code == 'ANALYSIS_SQL_REJECTED'
