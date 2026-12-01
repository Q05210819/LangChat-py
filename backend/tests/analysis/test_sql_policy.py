"""Read-only SQL policy: legal analytics queries pass, every write/escape is rejected.

The policy is the first of two independent guards. The executor additionally opens a
read-only transaction, but a statement that never reaches the database is safer, so these
tests assert the AST-level rejection itself.
"""

import pytest

from app.analysis.sql_policy import validate_readonly_sql
from app.api.errors import PlatformError

ALLOWED = {'users', 'orders'}


def accept(sql: str, *, db_type: str = 'POSTGRESQL', schemas=None) -> None:
    validate_readonly_sql(
        sql, db_type=db_type, allowed_tables=ALLOWED, allowed_schemas=schemas,
    )


def reject(sql: str, *, db_type: str = 'POSTGRESQL', schemas=None) -> PlatformError:
    with pytest.raises(PlatformError) as info:
        accept(sql, db_type=db_type, schemas=schemas)
    assert info.value.code == 'ANALYSIS_SQL_REJECTED'
    assert info.value.http_status == 400
    return info.value


@pytest.mark.parametrize(('db_type', 'sql'), [
    ('POSTGRESQL', 'SELECT id, name FROM users WHERE id > 10 ORDER BY id LIMIT 5'),
    ('MYSQL', 'SELECT `id`, `name` FROM `users` ORDER BY `id` LIMIT 5'),
    ('ORACLE', 'SELECT id, name FROM users WHERE ROWNUM <= 10'),
    ('SQLSERVER', 'SELECT TOP 10 id, name FROM users'),
    ('SQLITE', 'SELECT id, name FROM users LIMIT 5'),
])
def test_each_supported_dialect_accepts_a_plain_select(db_type, sql):
    accept(sql, db_type=db_type)


def test_join_aggregate_and_group_by_are_allowed():
    accept(
        'SELECT u.name, COUNT(o.id) AS order_count, SUM(o.amount) AS total '
        'FROM users u JOIN orders o ON o.user_id = u.id '
        'WHERE o.status = \'PAID\' GROUP BY u.name ORDER BY total DESC',
    )


def test_cte_alias_is_not_treated_as_a_table():
    accept(
        'WITH recent AS (SELECT id, user_id FROM orders WHERE id > 100) '
        'SELECT u.name, COUNT(*) FROM users u JOIN recent r ON r.user_id = u.id '
        'GROUP BY u.name',
    )


def test_cte_that_references_an_allowed_table_is_allowed():
    accept('WITH x AS (SELECT id FROM users) SELECT COUNT(*) FROM x')


def test_union_and_derived_table_are_allowed():
    accept(
        'SELECT name FROM users WHERE id < 10 '
        'UNION ALL SELECT name FROM (SELECT name FROM users WHERE id > 90) t',
    )


def test_schema_qualified_allowed_table_passes_with_matching_schema():
    accept('SELECT * FROM public.users', schemas={'public'})


def test_schema_qualified_table_passes_when_no_schema_allowlist_is_configured():
    accept('SELECT * FROM public.users')


def test_quoted_and_trailing_semicolon_are_accepted():
    accept('SELECT "id" FROM "users";')


def test_string_literal_containing_keywords_is_not_a_write():
    accept("SELECT 'DROP TABLE users' AS note FROM users")


def test_empty_sql_is_rejected():
    reject('   ')


def test_multiple_statements_are_rejected():
    reject('SELECT * FROM users; DROP TABLE users')


@pytest.mark.parametrize('sql', [
    'INSERT INTO users (id) VALUES (1)',
    'UPDATE users SET name = \'x\'',
    'DELETE FROM users',
    'MERGE INTO users t USING orders o ON t.id = o.id WHEN MATCHED THEN DELETE',
    'CREATE TABLE evil (id INT)',
    'DROP TABLE users',
    'ALTER TABLE users ADD COLUMN evil TEXT',
    'TRUNCATE TABLE users',
    'GRANT ALL ON users TO PUBLIC',
    'SET search_path TO evil',
    'COPY users TO \'/tmp/users.csv\'',
])
def test_write_and_ddl_statements_are_rejected(sql):
    reject(sql)


def test_write_cte_is_rejected():
    reject('WITH x AS (DELETE FROM users RETURNING id) SELECT * FROM x')


def test_select_into_is_rejected():
    reject('SELECT * INTO copied_users FROM users')


def test_row_locks_are_rejected():
    reject('SELECT * FROM users FOR UPDATE')
    reject('SELECT * FROM users FOR SHARE')


def test_unlisted_table_is_rejected():
    error = reject('SELECT * FROM secrets')
    assert 'secrets' in error.message


def test_cte_referencing_an_unlisted_table_is_rejected():
    reject('WITH x AS (SELECT * FROM secrets) SELECT * FROM x')


def test_system_schemas_are_rejected():
    reject('SELECT * FROM information_schema.tables')
    reject('SELECT * FROM pg_catalog.pg_user')
    reject('SELECT * FROM mysql.user', db_type='MYSQL')
    reject('SELECT * FROM sys.databases', db_type='SQLSERVER')


def test_wrong_schema_is_rejected_when_an_allowlist_is_configured():
    reject('SELECT * FROM other.users', schemas={'public'})


def test_statement_without_any_table_is_rejected():
    reject('SELECT 1')
    reject("SELECT NOW()")


@pytest.mark.parametrize(('db_type', 'sql'), [
    ('POSTGRESQL', 'SELECT pg_sleep(10) FROM users'),
    ('POSTGRESQL', "SELECT pg_read_file('/etc/passwd') FROM users"),
    ('POSTGRESQL', "SELECT set_config('statement_timeout', '0', false) FROM users"),
    ('MYSQL', "SELECT load_file('/etc/passwd') FROM users"),
    ('MYSQL', 'SELECT sleep(10) FROM users'),
    ('SQLSERVER', "SELECT xp_cmdshell('dir') FROM users"),
    ('ORACLE', "SELECT utl_http.request('http://evil') FROM users"),
    ('ORACLE', 'SELECT dbms_lock.sleep(10) FROM users'),
])
def test_dangerous_functions_are_rejected(db_type, sql):
    reject(sql, db_type=db_type)


def test_table_functions_are_rejected():
    reject('SELECT * FROM generate_series(1, 10)')
    reject("SELECT * FROM dblink('host=x', 'SELECT 1') AS t(a int)")


def test_explain_is_rejected():
    reject('EXPLAIN SELECT * FROM users')
