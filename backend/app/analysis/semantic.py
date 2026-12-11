"""Semantic definition layer and typed row-filter predicate compiler (WS9).

Two responsibilities live here:

* **Semantic definitions** — a versioned JSON document that maps business field ids and
  metrics onto *already introspected and authorised* physical table/column names. Nothing
  is ever guessed: a definition that references an unknown table or column is rejected.
* **Typed predicate AST v1** — the only way an administrator may express a row policy.
  Raw SQL fragments are never accepted. A predicate is compiled to a quoted identifier +
  named bind-parameter fragment for a fixed dialect; literals and principal references
  become bind parameters, so a value can never turn into SQL. Depth/node/array caps and
  type checks reject anything that does not fit the v1 grammar.

The compiled fragment is meant to be AND-intersected with the base scope (the caller's
filter can only narrow the result). Identifiers themselves come exclusively from the
validated field map, so the compiler cannot emit an unmapped column or an injected string.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import sqlglot
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlglot import exp

from app.analysis.entities import SemanticModel, SemanticModelRevision
from app.analysis.sql_policy import dialect_for
from app.analysis.structure import ConfiguredTable, parse_structure
from app.api.errors import PlatformError
from app.auth.entities import UserDepartment, now_ms
from app.auth.principal import Principal

SCHEMA_VERSION = '1'
AGGREGATIONS = frozenset({'SUM', 'COUNT', 'AVG', 'MIN', 'MAX'})
LITERAL_TYPES = frozenset({'STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'DATE', 'DATETIME'})
ALLOWED_OPS = frozenset({
    'eq', 'ne', 'gt', 'gte', 'lt', 'lte', 'in', 'not_in', 'contains', 'is_null',
})
REF_NAMES = frozenset({
    'principal.userId', 'principal.orgId', 'principal.primaryDepartmentId',
    'principal.departmentIds',
})
_NUMERIC_OPS = frozenset({'gt', 'gte', 'lt', 'lte'})
_COMPARISON_SQL = {
    'eq': '=', 'ne': '!=', 'gt': '>', 'gte': '>=', 'lt': '<', 'lte': '<=',
}

_STRING_TYPES = frozenset({
    'CHAR', 'VARCHAR', 'VARCHAR2', 'NCHAR', 'NVARCHAR', 'NVARCHAR2', 'TEXT', 'CLOB',
    'STRING', 'LONGTEXT', 'MEDIUMTEXT', 'TINYTEXT', 'UUID', 'ENUM',
})
_INTEGER_TYPES = frozenset({
    'INT', 'INTEGER', 'BIGINT', 'SMALLINT', 'TINYINT', 'MEDIUMINT', 'SERIAL',
    'BIGSERIAL', 'INT2', 'INT4', 'INT8',
})
_NUMBER_TYPES = frozenset({
    'NUMBER', 'NUMERIC', 'DECIMAL', 'DEC', 'FLOAT', 'DOUBLE', 'REAL', 'MONEY',
    'MONEY4', 'SMALLMONEY', 'FLOAT4', 'FLOAT8', 'DOUBLE PRECISION',
})
_BOOLEAN_TYPES = frozenset({'BOOL', 'BOOLEAN', 'BIT'})
_DATE_TYPES = frozenset({'DATE'})
_DATETIME_TYPES = frozenset({
    'DATETIME', 'TIMESTAMP', 'TIMESTAMPTZ', 'DATETIME2', 'SMALLDATETIME', 'TIME',
    'TIMETZ', 'TIMESTAMP WITH TIME ZONE', 'TIMESTAMP WITHOUT TIME ZONE',
})


def semantic_type(raw: str | None) -> str:
    """Map a physical SQL type string to one of the six predicate literal types."""
    name = (raw or '').strip().upper()
    # Drop a size/precision suffix such as ``VARCHAR(20)`` or ``NUMBER(10,2)``.
    if '(' in name:
        name = name.split('(', 1)[0].strip()
    if name in _INTEGER_TYPES:
        return 'INTEGER'
    if name in _NUMBER_TYPES:
        return 'NUMBER'
    if name in _BOOLEAN_TYPES:
        return 'BOOLEAN'
    if name in _DATE_TYPES:
        return 'DATE'
    if name in _DATETIME_TYPES:
        return 'DATETIME'
    if name in _STRING_TYPES:
        return 'STRING'
    return 'STRING'


@dataclass(frozen=True)
class FieldRef:
    semantic_field_id: str
    table: str
    column: str
    type: str
    sensitive: bool = False


def definition_hash(definition: dict[str, Any]) -> str:
    payload = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _physical_columns(tables: list[ConfiguredTable]) -> dict[str, dict[str, str]]:
    return {
        table.source_name: {column.source_name: column.type for column in table.columns}
        for table in tables
    }


def validate_definition(
    definition: Any, tables: list[ConfiguredTable],
) -> list[str]:
    """Return a list of validation errors; an empty list means the definition is valid."""
    errors: list[str] = []
    if not isinstance(definition, dict):
        return ['definition 必须是 JSON 对象']
    version = definition.get('schemaVersion', SCHEMA_VERSION)
    if not isinstance(version, str) or not version.strip():
        errors.append('schemaVersion 必须是非空字符串')

    physical = _physical_columns(tables)
    declared_tables = definition.get('tables')
    if not isinstance(declared_tables, list) or not declared_tables:
        errors.append('definition.tables 必须是非空数组')
        declared_tables = []

    field_ids: set[str] = set()
    table_fields: dict[str, set[str]] = {}
    for table_node in declared_tables:
        if not isinstance(table_node, dict):
            errors.append('tables 节点必须是对象')
            continue
        source = str(table_node.get('sourceTableName') or '').strip()
        if not source:
            errors.append('tables 缺少 sourceTableName')
            continue
        if source not in physical:
            errors.append(f'表 {source} 未导入、未启用或未授权')
            continue
        fields = table_node.get('fields')
        if not isinstance(fields, list) or not fields:
            errors.append(f'表 {source} 的 fields 必须是非空数组')
            continue
        seen: set[str] = set()
        for field_node in fields:
            if not isinstance(field_node, dict):
                errors.append(f'表 {source} 的字段必须是对象')
                continue
            field_id = str(field_node.get('semanticFieldId') or '').strip()
            column = str(field_node.get('column') or '').strip()
            if not field_id:
                errors.append(f'表 {source} 存在缺少 semanticFieldId 的字段')
                continue
            if field_id in field_ids:
                errors.append(f'重复的 semanticFieldId：{field_id}')
                continue
            if not column:
                errors.append(f'字段 {field_id} 缺少 column')
                continue
            if column not in physical[source]:
                errors.append(f'字段 {field_id} 引用了未授权列：{source}.{column}')
                continue
            physical_type = semantic_type(physical[source][column])
            declared_type = field_node.get('type')
            if declared_type is not None:
                if semantic_type(str(declared_type)) != physical_type:
                    errors.append(
                        f'字段 {field_id} 类型 {declared_type} 与物理列类型不兼容',
                    )
            sensitive = field_node.get('sensitive', False)
            if not isinstance(sensitive, bool):
                errors.append(f'字段 {field_id} 的 sensitive 必须是布尔值')
            field_ids.add(field_id)
            seen.add(field_id)
        table_fields[source] = seen

    for metric in definition.get('metrics') or []:
        if not isinstance(metric, dict):
            errors.append('metrics 节点必须是对象')
            continue
        metric_id = str(metric.get('id') or '').strip()
        table = str(metric.get('table') or '').strip()
        aggregation = str(metric.get('aggregation') or '').upper()
        field = str(metric.get('field') or '').strip()
        if not metric_id:
            errors.append('metric 缺少 id')
        if aggregation not in AGGREGATIONS:
            errors.append(f'指标 {metric_id} 使用了不允许的聚合：{aggregation}')
        if table not in table_fields:
            errors.append(f'指标 {metric_id} 引用了未声明表：{table}')
        elif field and field not in table_fields.get(table, set()):
            errors.append(f'指标 {metric_id} 引用了未声明字段：{field}')

    return errors


def build_field_map(definition: dict[str, Any], tables: list[ConfiguredTable]) -> dict[str, FieldRef]:
    physical = _physical_columns(tables)
    result: dict[str, FieldRef] = {}
    for table_node in definition.get('tables') or []:
        source = str(table_node.get('sourceTableName') or '').strip()
        if source not in physical:
            continue
        for field_node in table_node.get('fields') or []:
            field_id = str(field_node.get('semanticFieldId') or '').strip()
            column = str(field_node.get('column') or '').strip()
            if not field_id or column not in physical[source]:
                continue
            result[field_id] = FieldRef(
                semantic_field_id=field_id,
                table=source,
                column=column,
                type=semantic_type(physical[source][column]),
                sensitive=bool(field_node.get('sensitive', False)),
            )
    return result


def _reject(message: str) -> PlatformError:
    return PlatformError('ANALYSIS_PREDICATE_INVALID', message, 400)


class _Compiler:
    def __init__(
        self, *, fields: dict[str, FieldRef], principal: Principal,
        ref_values: dict[str, Any], db_type: str,
        max_depth: int, max_nodes: int, max_in: int,
    ):
        self.fields = fields
        self.principal = principal
        self.ref_values = ref_values
        self.dialect = dialect_for(db_type)
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.max_in = max_in
        self.params: dict[str, Any] = {}
        self._counter = 0
        self._nodes = 0

    def _bind(self, value: Any) -> str:
        name = f'p{self._counter}'
        self._counter += 1
        self.params[name] = value
        return f':{name}'

    def _ident(self, name: str) -> str:
        return exp.column(name, quoted=True).sql(dialect=self.dialect)

    def compile(self, node: Any, depth: int = 0) -> str:
        if depth > self.max_depth:
            raise _reject(f'predicate 嵌套超过最大深度 {self.max_depth}')
        self._nodes += 1
        if self._nodes > self.max_nodes:
            raise _reject(f'predicate 节点数超过上限 {self.max_nodes}')
        if not isinstance(node, dict) or not node:
            raise _reject('predicate 节点必须是非空对象')
        # A leaf carries ``field``/``op``/``value``; a combinator carries a single key.
        if 'field' in node:
            return self._leaf(node, depth)
        if len(node) != 1:
            raise _reject('predicate 节点必须恰好包含一个键')
        (key, value), = node.items()
        if key == 'and':
            return self._logic('AND', value, depth)
        if key == 'or':
            return self._logic('OR', value, depth)
        if key == 'not':
            if isinstance(value, list):
                raise _reject('not 必须恰好包含一个子句')
            return f'NOT ({self.compile(value, depth + 1)})'
        raise _reject(f'未知 predicate 节点：{key}')

    def _logic(self, joiner: str, children: Any, depth: int) -> str:
        if not isinstance(children, list) or not children:
            raise _reject(f'{joiner.lower()} 至少需要 1 个子句')
        parts = [self.compile(child, depth + 1) for child in children]
        return '(' + f' {joiner} '.join(parts) + ')'

    def _leaf(self, node: dict, depth: int) -> str:
        if set(node) - {'field', 'op', 'value'}:
            raise _reject('predicate 字段节点包含未知键')
        field_id = node.get('field')
        op = node.get('op')
        if not isinstance(field_id, str) or field_id not in self.fields:
            raise _reject(f'未知语义字段：{field_id}')
        if op not in ALLOWED_OPS:
            raise _reject(f'未知运算符：{op}')
        ref = self.fields[field_id]
        column = self._ident(ref.column)
        has_value = 'value' in node
        if op == 'is_null':
            if has_value:
                raise _reject('is_null 不得携带 value')
            return f'{column} IS NULL'
        if not has_value:
            raise _reject(f'{op} 缺少 value')
        value = node.get('value')
        if not isinstance(value, dict) or len(value) != 1:
            raise _reject('value 必须仅包含 literal 或 ref')
        if 'literal' in value:
            return self._literal(column, ref, op, value['literal'])
        if 'ref' in value:
            return self._reference(column, op, value['ref'])
        raise _reject('value 必须仅包含 literal 或 ref')

    def _check_type(self, ref: FieldRef, op: str, literal_type: str) -> None:
        if literal_type not in LITERAL_TYPES:
            raise _reject(f'未知 literal 类型：{literal_type}')
        if op in _NUMERIC_OPS:
            if literal_type not in {'INTEGER', 'NUMBER', 'DATE', 'DATETIME'}:
                raise _reject(f'{op} 只允许数字或日期类型')
        if op == 'contains' and literal_type != 'STRING':
            raise _reject('contains 只允许 STRING')
        if op in {'eq', 'ne', 'in', 'not_in'} and literal_type != ref.type:
            raise _reject(
                f'{op} 的值类型 {literal_type} 与字段 {ref.semantic_field_id} 类型 {ref.type} 不匹配',
            )

    def _literal(self, column: str, ref: FieldRef, op: str, literal: Any) -> str:
        if not isinstance(literal, dict):
            raise _reject('literal 必须是对象')
        literal_type = str(literal.get('type') or '').upper()
        if 'value' not in literal:
            raise _reject('literal 缺少 value')
        raw = literal['value']
        self._check_type(ref, op, literal_type)
        if op in {'in', 'not_in'}:
            if not isinstance(raw, list):
                raise _reject(f'{op} 的值必须是数组')
            if len(raw) > self.max_in:
                raise _reject(f'{op} 数组超过上限 {self.max_in}')
            if not raw:
                raise _reject(f'{op} 数组不能为空')
            for item in raw:
                self._check_literal_value(literal_type, item)
            placeholders = ', '.join(self._bind(item) for item in raw)
            operator = 'IN' if op == 'in' else 'NOT IN'
            return f'{column} {operator} ({placeholders})'
        if op == 'contains':
            if not isinstance(raw, str):
                raise _reject('contains 的值必须是字符串')
            return f'{column} LIKE {self._bind(f"%{raw}%")}'
        self._check_literal_value(literal_type, raw)
        return f'{column} {_COMPARISON_SQL[op]} {self._bind(raw)}'

    @staticmethod
    def _check_literal_value(literal_type: str, value: Any) -> None:
        if literal_type in {'INTEGER'}:
            if not isinstance(value, int) or isinstance(value, bool):
                raise _reject('INTEGER 字面值必须是整数')
        elif literal_type in {'NUMBER'}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise _reject('NUMBER 字面值必须是数字')
        elif literal_type == 'BOOLEAN':
            if not isinstance(value, bool):
                raise _reject('BOOLEAN 字面值必须是布尔值')
        elif literal_type == 'STRING':
            if not isinstance(value, str):
                raise _reject('STRING 字面值必须是字符串')
        elif literal_type in {'DATE', 'DATETIME'}:
            if not isinstance(value, str):
                raise _reject(f'{literal_type} 字面值必须是字符串')

    def _reference(self, column: str, op: str, ref_name: Any) -> str:
        if not isinstance(ref_name, str) or ref_name not in REF_NAMES:
            raise _reject(f'未知 principal 引用：{ref_name}')
        if op not in {'eq', 'ne', 'in', 'not_in'}:
            raise _reject(f'{op} 不允许 principal 引用')
        value = self.ref_values.get(ref_name)
        if op in {'in', 'not_in'}:
            if not isinstance(value, list) or not value:
                raise _reject(f'{ref_name} 不是可用的数组引用')
            placeholders = ', '.join(self._bind(item) for item in value)
            operator = 'IN' if op == 'in' else 'NOT IN'
            return f'{column} {operator} ({placeholders})'
        if value is None or isinstance(value, list):
            raise _reject(f'{ref_name} 不是可用的标量引用')
        return f'{column} {_COMPARISON_SQL[op]} {self._bind(value)}'


def compile_predicate(
    predicate: Any, *,
    fields: dict[str, FieldRef],
    principal: Principal,
    db_type: str,
    ref_values: dict[str, Any] | None = None,
    max_depth: int = 8,
    max_nodes: int = 128,
    max_in: int = 100,
) -> tuple[str, dict[str, Any]]:
    """Compile a typed predicate to ``(sql_fragment, params)`` or raise a 400 error."""
    if not isinstance(predicate, dict):
        raise _reject('row_filter 必须是对象')
    compiler = _Compiler(
        fields=fields, principal=principal, ref_values=ref_values or {},
        db_type=db_type, max_depth=max_depth, max_nodes=max_nodes, max_in=max_in,
    )
    fragment = compiler.compile(predicate)
    return fragment, compiler.params


def validate_semantic_columns(
    sql: str, *, db_type: str, allowed: dict[str, set[str]],
) -> None:
    """Reject a statement that references a column outside the authorised set.

    ``allowed`` maps a physical table's last name segment to the allowed column names.
    Unqualified columns must appear in at least one allowed table; this is deliberately
    strict because the reviewed SQL is model-authored and untrusted.
    """
    dialect = dialect_for(db_type)
    try:
        statements = [item for item in sqlglot.parse(sql or '', read=dialect) if item]
    except sqlglot.errors.ParseError:
        return  # the read-only AST policy owns parse errors
    if len(statements) != 1:
        return
    statement = statements[0]
    table_columns: dict[str, set[str]] = {}
    select_aliases = {
        alias.alias for alias in statement.find_all(exp.Alias) if alias.alias
    }
    all_columns = set().union(*allowed.values()) if allowed else set()
    for table in statement.find_all(exp.Table):
        name = (table.name or '').strip()
        if name in allowed:
            table_columns[name] = allowed[name]
    for column in statement.find_all(exp.Column):
        col = (column.name or '').strip()
        if not col or col == '*':
            continue
        if col in select_aliases:
            continue
        owner = (column.table or '').strip()
        if owner:
            allowed_cols = table_columns.get(owner)
            if allowed_cols is not None and col not in allowed_cols:
                raise PlatformError(
                    'ANALYSIS_COLUMN_REJECTED', f'不允许访问未授权列：{owner}.{col}', 400,
                )
        elif all_columns and col not in all_columns:
            raise PlatformError('ANALYSIS_COLUMN_REJECTED', f'不允许访问未授权列：{col}', 400)


class SemanticModelService:
    """CRUD for semantic models and their append-only revisions."""

    async def list(
        self, db: AsyncSession, principal: Principal, datasource_id: str,
    ) -> list[SemanticModel]:
        rows = await db.scalars(select(SemanticModel).where(
            SemanticModel.organization_id == principal.organization_id,
            SemanticModel.datasource_id == datasource_id,
        ).order_by(SemanticModel.update_time.desc(), SemanticModel.id))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, model_id: str,
    ) -> SemanticModel:
        row = await db.scalar(select(SemanticModel).where(
            SemanticModel.id == model_id,
            SemanticModel.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '语义模型不存在', 404)
        return row

    async def current_definition(
        self, db: AsyncSession, model: SemanticModel,
    ) -> tuple[dict[str, Any], SemanticModelRevision | None]:
        if not model.current_revision_id:
            raise PlatformError('ANALYSIS_SEMANTIC_INVALID', '语义模型没有可用版本', 400)
        revision = await db.get(SemanticModelRevision, model.current_revision_id)
        if revision is None:
            raise PlatformError('ANALYSIS_SEMANTIC_INVALID', '语义模型版本缺失', 400)
        return json.loads(revision.definition_json or '{}'), revision

    async def context(
        self, db: AsyncSession, principal: Principal, datasource,
        semantic_model_id: str | None,
    ) -> tuple[str | None, frozenset[str]]:
        """Resolve an authorised semantic revision and the columns it marks sensitive."""
        model_id = (semantic_model_id or '').strip()
        if not model_id:
            return None, frozenset()
        model = await self.load(db, principal, model_id)
        if model.datasource_id != datasource.id or model.status != 'ACTIVE':
            raise PlatformError(
                'ANALYSIS_SEMANTIC_INVALID', '语义模型不属于该数据源或已停用', 400,
            )
        definition, revision = await self.current_definition(db, model)
        field_map = build_field_map(definition, parse_structure(datasource.structure_json))
        return revision.id, frozenset(
            ref.column for ref in field_map.values() if ref.sensitive
        )

    async def _next_revision_no(self, db: AsyncSession, model_id: str) -> int:
        rows = await db.scalars(select(SemanticModelRevision.revision_no).where(
            SemanticModelRevision.semantic_model_id == model_id,
        ))
        numbers = [int(value) for value in rows]
        return (max(numbers) + 1) if numbers else 1

    async def _append_revision(
        self, db: AsyncSession, principal: Principal, model: SemanticModel,
        definition: dict[str, Any],
    ) -> SemanticModelRevision:
        revision = SemanticModelRevision(
            organization_id=model.organization_id,
            semantic_model_id=model.id,
            revision_no=await self._next_revision_no(db, model.id),
            schema_version=str(definition.get('schemaVersion', SCHEMA_VERSION)),
            definition_json=json.dumps(definition, ensure_ascii=False, sort_keys=True),
            definition_hash=definition_hash(definition),
            creator=principal.subject_id,
            create_time=now_ms(),
        )
        db.add(revision)
        await db.flush()
        model.current_revision_id = revision.id
        return revision

    def _ensure_valid(
        self, definition: Any, tables: list[ConfiguredTable],
    ) -> dict[str, Any]:
        errors = validate_definition(definition, tables)
        if errors:
            raise PlatformError(
                'ANALYSIS_SEMANTIC_INVALID', '语义定义无效：' + '；'.join(errors), 400,
            )
        return definition

    async def create(
        self, db: AsyncSession, principal: Principal, datasource,
        name: str, definition: Any,
    ) -> SemanticModel:
        tables = parse_structure(datasource.structure_json)
        self._ensure_valid(definition, tables)
        owner_id = principal.user_id if principal.kind == 'USER' else None
        department_id = None
        if owner_id:
            department_id = await db.scalar(select(UserDepartment.department_id).where(
                UserDepartment.user_id == owner_id,
                UserDepartment.is_primary.is_(True),
            ))
        model = SemanticModel(
            organization_id=principal.organization_id,
            department_id=department_id,
            owner_id=owner_id,
            datasource_id=datasource.id,
            name=name.strip(),
            status='ACTIVE',
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(model)
        await db.flush()
        await self._append_revision(db, principal, model, definition)
        await db.flush()
        return model

    async def add_revision(
        self, db: AsyncSession, principal: Principal, datasource,
        model: SemanticModel, definition: Any,
    ) -> SemanticModelRevision:
        tables = parse_structure(datasource.structure_json)
        self._ensure_valid(definition, tables)
        revision = await self._append_revision(db, principal, model, definition)
        model.updater = principal.subject_id
        await db.flush()
        return revision

    def validate(self, datasource, definition: Any) -> tuple[bool, list[str]]:
        errors = validate_definition(definition, parse_structure(datasource.structure_json))
        return (not errors), errors
