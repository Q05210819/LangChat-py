"""AST-level read-only SQL policy.

The model is untrusted input. A statement is accepted only when it parses as a single
SELECT/UNION/INTERSECT/EXCEPT over explicitly authorized tables, contains no write or
locking node anywhere (including CTEs), does not touch system schemas, and does not call a
function that can read files, sleep, execute commands or reach the network. The executor
still opens a read-only transaction; this policy is the first, cheaper guard.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from app.api.errors import PlatformError

DIALECTS = {
    'POSTGRESQL': 'postgres',
    'MYSQL': 'mysql',
    'ORACLE': 'oracle',
    'SQLSERVER': 'tsql',
    'SQLITE': 'sqlite',
}

SYSTEM_SCHEMAS = frozenset({
    'information_schema', 'pg_catalog', 'pg_toast', 'pg_temp', 'pg_largeobject',
    'mysql', 'sys', 'performance_schema',
})

# Functions that read files, sleep, execute OS commands, or open outbound connections.
DANGEROUS_FUNCTIONS = frozenset({
    'pg_sleep', 'pg_read_file', 'pg_read_binary_file', 'pg_ls_dir', 'pg_stat_file',
    'pg_terminate_backend', 'pg_cancel_backend', 'pg_advisory_lock',
    'pg_advisory_xact_lock', 'pg_reload_conf', 'pg_rotate_logfile',
    'lo_import', 'lo_export', 'dblink', 'dblink_exec', 'query_to_xml',
    'set_config', 'pg_notify',
    'sleep', 'benchmark', 'load_file', 'into_outfile', 'into_dumpfile',
    'xp_cmdshell', 'openrowset', 'opendatasource', 'sp_executesql',
})

# sqlglot drops the package qualifier on Oracle calls (``utl_http.request`` becomes
# ``REQUEST``), so the raw statement is scanned for these packages as well.
DANGEROUS_PACKAGES = frozenset({
    'utl_http', 'utl_file', 'utl_tcp', 'utl_smtp', 'utl_inaddr',
    'dbms_lock', 'dbms_pipe', 'dbms_scheduler', 'dbms_java', 'dbms_xmldom',
})

_FUNCTION_CALL = re.compile(
    r'(?<![\w$])(' + '|'.join(sorted(DANGEROUS_FUNCTIONS)) + r')\s*\(',
    re.IGNORECASE,
)
_PACKAGE_CALL = re.compile(
    r'(?<![\w$])(' + '|'.join(sorted(DANGEROUS_PACKAGES)) + r')\s*\.',
    re.IGNORECASE,
)

_WRITE_NODES = tuple(
    node for node in (
        getattr(exp, name, None) for name in (
            'Insert', 'Update', 'Delete', 'Merge', 'Create', 'Drop', 'Alter',
            'TruncateTable', 'Into', 'Lock', 'Command', 'Copy', 'Grant', 'Set',
            'Use', 'Transaction', 'Commit', 'Rollback', 'LoadData',
        )
    ) if isinstance(node, type)
)

_TOP_LEVEL = (exp.Select, exp.SetOperation)


def _reject(message: str) -> PlatformError:
    return PlatformError('ANALYSIS_SQL_REJECTED', message, 400)


def dialect_for(db_type: str) -> str:
    value = (db_type or '').strip().upper()
    return DIALECTS.get(value, value.lower() or 'postgres')


def _normalize_name(value: str | None) -> str:
    return (value or '').strip().strip('`"[]').lower()


def _last_segment(value: str) -> str:
    return _normalize_name(value.rsplit('.', 1)[-1])


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return (node.name or '').lower()
    return (node.sql_name() or '').lower()


def validate_readonly_sql(
    sql: str,
    *,
    db_type: str,
    allowed_tables: Iterable[str],
    allowed_schemas: Iterable[str] | None = None,
) -> None:
    text = (sql or '').strip()
    if not text:
        raise _reject('SQL 不能为空')

    try:
        statements = [item for item in sqlglot.parse(text, read=dialect_for(db_type)) if item]
    except ParseError as exc:
        raise _reject('SQL 无法解析') from exc
    if len(statements) != 1:
        raise _reject('只允许执行单条 SQL 语句')

    statement = statements[0]
    if not isinstance(statement, _TOP_LEVEL):
        raise _reject('只允许执行 SELECT 或 WITH 查询')

    for node in statement.walk():
        if isinstance(node, _WRITE_NODES):
            raise _reject('SQL 包含写入、DDL 或锁定操作')
    if isinstance(statement, exp.Command):
        raise _reject('只允许执行 SELECT 或 WITH 查询')

    allowed = {_last_segment(name) for name in allowed_tables if str(name).strip()}
    schemas = None
    if allowed_schemas is not None:
        schemas = {_normalize_name(name) for name in allowed_schemas if str(name).strip()}

    cte_names = {
        _normalize_name(cte.alias) for cte in statement.find_all(exp.CTE) if cte.alias
    }

    seen_tables = 0
    for table in statement.find_all(exp.Table):
        name = _normalize_name(table.name)
        schema = _normalize_name(table.db)
        catalog = _normalize_name(table.catalog)
        if not name:
            # Table-valued functions (generate_series, dblink, ...) have no name.
            raise _reject('不允许调用表函数')
        if schema in SYSTEM_SCHEMAS or catalog in SYSTEM_SCHEMAS:
            raise _reject(f'不允许访问系统 schema：{schema or catalog}')
        if not schema and not catalog and name in cte_names:
            continue
        if schemas is not None and schema and schema not in schemas:
            raise _reject(f'不允许访问 schema：{schema}')
        if name not in allowed:
            raise _reject(f'不允许访问未授权的表：{table.name}')
        seen_tables += 1

    if seen_tables == 0:
        raise _reject('查询必须引用至少一张已授权的表')

    for node in statement.find_all(exp.Func):
        if _function_name(node) in DANGEROUS_FUNCTIONS:
            raise _reject(f'不允许调用函数：{_function_name(node)}')
    if _FUNCTION_CALL.search(text) or _PACKAGE_CALL.search(text):
        raise _reject('SQL 包含不允许调用的函数或程序包')
