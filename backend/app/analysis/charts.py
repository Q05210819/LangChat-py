"""Controlled ECharts option builder, ported from the reference implementation.

The model may only ask for ``auto``/``bar``/``line``/``pie``/``none``; the option shape is
built here so arbitrary model-authored JavaScript-like configuration never reaches the
frontend. A result without rows or without a numeric column produces no chart.
"""

from __future__ import annotations

from typing import Any

SUPPORTED_CHART_TYPES = ('auto', 'bar', 'line', 'pie', 'none')
DEFAULT_TITLE = '智能问数结果'


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _normalize_type(requested: str | None) -> str:
    value = (requested or 'auto').strip().lower()
    return value if value in SUPPORTED_CHART_TYPES else 'auto'


def _default_title(title: str | None) -> str:
    return title.strip() if title and title.strip() else DEFAULT_TITLE


def _base_option(title: str | None) -> dict[str, Any]:
    return {
        'title': {'text': _default_title(title), 'left': 'center'},
        'tooltip': {'trigger': 'axis'},
        'legend': {'bottom': 0},
    }


def _axis_option(
    chart_type: str,
    title: str | None,
    category: str,
    numeric: list[str],
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    option = _base_option(title)
    option['grid'] = {'top': 54, 'right': 24, 'bottom': 36, 'left': 56}
    option['xAxis'] = {'type': 'category', 'data': [row.get(category) for row in rows]}
    option['yAxis'] = {'type': 'value'}
    series = []
    for column in numeric:
        item = {
            'name': column,
            'type': chart_type,
            'data': [row.get(column) for row in rows],
        }
        if chart_type == 'line':
            item['smooth'] = True
        series.append(item)
    option['series'] = series
    return option


def _pie_option(
    title: str | None, category: str, value_column: str, rows: list[dict[str, Any]],
) -> dict[str, Any]:
    option = _base_option(title)
    option['series'] = [{
        'name': value_column,
        'type': 'pie',
        'radius': ['36%', '68%'],
        'data': [
            {'name': str(row.get(category)), 'value': row.get(value_column)}
            for row in rows
        ],
    }]
    return option


def build_chart(
    requested_type: str | None,
    title: str | None,
    columns: list[str],
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return ``{}`` when no chart is appropriate, else the event payload."""
    if not rows or not columns:
        return {}
    chart_type = _normalize_type(requested_type)
    if chart_type == 'none':
        return {}

    numeric = [
        column for column in columns
        if any(_is_number(row.get(column)) for row in rows)
    ]
    if not numeric:
        return {}
    category = next(
        (column for column in columns if column not in numeric), columns[0],
    )
    if chart_type == 'auto':
        lowered = category.lower()
        chart_type = 'line' if any(
            token in lowered for token in ('date', 'time', '日期')
        ) else 'bar'

    option = (
        _pie_option(title, category, numeric[0], rows)
        if chart_type == 'pie'
        else _axis_option(chart_type, title, category, numeric, rows)
    )
    return {'chart_type': chart_type, 'option': option, 'title': _default_title(title)}
