"""Semantic table layer stored in ``Datasource.structure_json``.

Operators import physical tables and give them business names, comments and an
imported/enabled flag. Only tables that are both imported and enabled are visible to the
model; ``sourceTableName`` (defaulting to ``tableName``) is the real SQL identifier and is
also what the frontend sends back in ``tableNames``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.api.errors import PlatformError


@dataclass(frozen=True)
class ConfiguredColumn:
    source_name: str
    ai_name: str
    type: str = ''
    comment: str = ''


@dataclass(frozen=True)
class ConfiguredTable:
    name: str
    source_name: str
    comment: str = ''
    columns: tuple[ConfiguredColumn, ...] = field(default_factory=tuple)


def _text(value: object, default: str = '') -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return default


def _configured_column(node: dict) -> ConfiguredColumn:
    ai_name = _text(node.get('name'))
    source_name = _text(node.get('originalName'), ai_name)
    return ConfiguredColumn(
        source_name=source_name,
        ai_name=ai_name,
        type=_text(node.get('type')),
        comment=_text(node.get('comment')),
    )


def parse_structure(raw: str | None) -> list[ConfiguredTable]:
    """Parse the stored structure; malformed content yields no tables (never raises)."""
    if not raw or not raw.strip():
        return []
    try:
        document = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(document, dict):
        return []
    nodes = document.get('tables')
    if not isinstance(nodes, list):
        return []

    tables: list[ConfiguredTable] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if node.get('imported') is not True or node.get('enabled') is False:
            continue
        name = _text(node.get('tableName'))
        source_name = _text(node.get('sourceTableName'), name)
        if not source_name.strip():
            continue
        columns_node = node.get('columns')
        columns = tuple(
            _configured_column(column)
            for column in (columns_node if isinstance(columns_node, list) else [])
            if isinstance(column, dict)
        )
        tables.append(ConfiguredTable(
            name=name,
            source_name=source_name,
            comment=_text(node.get('tableComment')),
            columns=columns,
        ))
    return tables


def validate_structure_json(raw: str | None) -> str:
    """Validate the operator-supplied JSON before persisting it verbatim."""
    text = raw or ''
    if not text.strip():
        return ''
    try:
        document = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise PlatformError('COMMON_400', '表结构配置必须是合法 JSON', 400) from exc
    if not isinstance(document, dict):
        raise PlatformError('COMMON_400', '表结构配置必须是 JSON 对象', 400)
    tables = document.get('tables')
    if tables is not None and not isinstance(tables, list):
        raise PlatformError('COMMON_400', '表结构配置的 tables 必须是数组', 400)
    return text


def schema_prompt(tables: list[ConfiguredTable]) -> str:
    lines: list[str] = []
    for table in tables:
        header = f'\n表 {table.source_name}'
        if table.name != table.source_name:
            header += f'（业务名称：{table.name}）'
        if table.comment.strip():
            header += f'：{table.comment}'
        lines.append(header)
        for column in table.columns:
            line = f'- {column.source_name} {column.type}'
            if column.ai_name != column.source_name:
                line += f'，业务字段名：{column.ai_name}'
            if column.comment.strip():
                line += f'，含义：{column.comment}'
            lines.append(line)
    return '\n'.join(lines) + ('\n' if lines else '')
