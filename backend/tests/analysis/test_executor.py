"""Read-only executor: real SQLite queries, row caps, timeouts and introspection.

SQLite is used as a real database engine (not a mock) so the executor's read-only
transaction, row limiting and error mapping are exercised end to end. PostgreSQL uses the
same code path with a different driver and a real read-only transaction; that leg is
pending a live server (see docs/implementation-progress.md).
"""

import sqlite3

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.analysis.drivers import ConnectionSpec
from app.analysis.executor import QueryResult, SqlExecutor
from app.api.errors import PlatformError
from app.settings import Settings


@pytest.fixture
def demo_db(tmp_path):
    path = tmp_path / 'demo.db'
    connection = sqlite3.connect(path)
    connection.executescript(
        '''
        CREATE TABLE users (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            score REAL
        );
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            amount NUMERIC
        );
        INSERT INTO users (id, name, score) VALUES
            (1, 'Alice', 91.5), (2, 'Bob', 78.0), (3, 'Cara', 88.25);
        INSERT INTO orders (id, user_id, amount) VALUES
            (1, 1, 10.5), (2, 1, 20.0), (3, 2, 5.25), (4, 3, 7.75);
        ''',
    )
    connection.commit()
    connection.close()
    return path


def spec(path) -> ConnectionSpec:
    return ConnectionSpec(db_type='SQLITE', url=str(path))


def executor(path=None, *, factory=None, **overrides) -> SqlExecutor:
    values = {
        'analysis_query_timeout_seconds': 5,
        'analysis_connect_timeout_seconds': 2,
        'analysis_max_rows': 1000,
    }
    values.update(overrides)

    def default_factory(connection: ConnectionSpec):
        return create_async_engine(
            f'sqlite+aiosqlite:///{path}', poolclass=NullPool,
        )

    return SqlExecutor(Settings(_env_file=None, **values), engine_factory=factory or default_factory)


async def test_select_returns_columns_and_rows(demo_db):
    result = await executor(demo_db).execute(
        spec(demo_db),
        'SELECT name, score FROM users ORDER BY id',
        allowed_tables={'users'},
    )
    assert isinstance(result, QueryResult)
    assert result.columns == ['name', 'score']
    assert result.rows == [
        {'name': 'Alice', 'score': 91.5},
        {'name': 'Bob', 'score': 78.0},
        {'name': 'Cara', 'score': 88.25},
    ]
    assert result.row_count == 3
    assert result.truncated is False


async def test_aggregate_and_join_run_on_a_real_engine(demo_db):
    result = await executor(demo_db).execute(
        spec(demo_db),
        'SELECT u.name, COUNT(o.id) AS order_count, SUM(o.amount) AS total '
        'FROM users u JOIN orders o ON o.user_id = u.id GROUP BY u.name ORDER BY u.name',
        allowed_tables={'users', 'orders'},
    )
    assert result.columns == ['name', 'order_count', 'total']
    assert result.rows[0] == {'name': 'Alice', 'order_count': 2, 'total': 30.5}
    assert result.row_count == 3


async def test_row_limit_is_enforced_and_truncation_is_reported(demo_db):
    result = await executor(demo_db, analysis_max_rows=2).execute(
        spec(demo_db),
        'SELECT id FROM users ORDER BY id',
        allowed_tables={'users'},
    )
    assert [row['id'] for row in result.rows] == [1, 2]
    assert result.row_count == 2
    assert result.truncated is True


async def test_policy_rejection_happens_before_any_connection(demo_db):
    def exploding_factory(connection: ConnectionSpec):
        raise AssertionError('the database must not be contacted for rejected SQL')

    svc = executor(demo_db, factory=exploding_factory)
    with pytest.raises(PlatformError) as info:
        await svc.execute(spec(demo_db), 'DELETE FROM users', allowed_tables={'users'})
    assert info.value.code == 'ANALYSIS_SQL_REJECTED'


async def test_unlisted_table_is_rejected_before_execution(demo_db):
    with pytest.raises(PlatformError) as info:
        await executor(demo_db).execute(
            spec(demo_db), 'SELECT * FROM orders', allowed_tables={'users'},
        )
    assert info.value.code == 'ANALYSIS_SQL_REJECTED'


async def test_query_error_is_mapped_without_leaking_details(demo_db):
    with pytest.raises(PlatformError) as info:
        await executor(demo_db).execute(
            spec(demo_db), 'SELECT missing_column FROM users', allowed_tables={'users'},
        )
    assert info.value.code == 'ANALYSIS_QUERY_FAILED'
    assert 'missing_column' not in info.value.message


async def test_unsupported_driver_fails_honestly():
    # MySQL is a supported T13 dialect; an actual unsupported type must fail closed.
    with pytest.raises(PlatformError) as info:
        await executor().test_connection(ConnectionSpec(db_type='MONGODB', host='db'))
    assert info.value.code == 'ANALYSIS_DRIVER_UNSUPPORTED'


async def test_connection_test_succeeds_against_a_real_database(demo_db):
    assert await executor(demo_db).test_connection(spec(demo_db)) is True


async def test_connection_test_maps_connect_failure(tmp_path):
    # A directory is not a SQLite database file: connecting must fail, not pass silently.
    with pytest.raises(PlatformError) as info:
        await executor(tmp_path).test_connection(spec(tmp_path))
    assert info.value.code == 'ANALYSIS_CONNECT_FAILED'


async def test_query_timeout_is_reported(demo_db):
    heavy = (
        'SELECT COUNT(*) AS n FROM users a1, users a2, users a3, users a4, users a5, '
        'users a6, users a7, users a8, users a9, users a10, users a11, users a12, users a13'
    )
    svc = executor(demo_db, analysis_query_timeout_seconds=0.001)
    with pytest.raises(PlatformError) as info:
        await svc.execute(spec(demo_db), heavy, allowed_tables={'users'})
    assert info.value.code == 'ANALYSIS_QUERY_TIMEOUT'


async def test_introspection_returns_tables_columns_and_primary_keys(demo_db):
    tables = await executor(demo_db).introspect(spec(demo_db))
    by_name = {table['tableName']: table for table in tables}
    assert set(by_name) == {'users', 'orders'}

    users = by_name['users']
    assert users['tableComment'] == ''
    columns = {column['name']: column for column in users['columns']}
    assert columns['id']['primaryKey'] is True
    assert columns['id']['nullable'] is False
    assert columns['name']['nullable'] is False
    assert columns['score']['nullable'] is True
    assert columns['name']['type'] == 'TEXT'

    orders = {column['name']: column for column in by_name['orders']['columns']}
    assert orders['user_id']['nullable'] is False
