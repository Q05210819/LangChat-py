"""Natural-language analysis over an authorized subset of tables.

The model is a controlled tool loop: it may only call ``query_data`` (read-only SQL),
``inspect_selected_tables`` and ``get_current_time``. SQL passes the AST policy *and* runs
in a read-only transaction. Every successful query is rendered as a table event plus an
optional server-built ECharts option, so the model never authors chart configuration.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.analysis.charts import DEFAULT_TITLE, build_chart
from app.analysis.datasources import DatasourceService
from app.analysis.drivers import ConnectionSpec
from app.analysis.entities import Datasource
from app.analysis.executor import QueryResult, SqlExecutor
from app.analysis.reviews import QueryReviewService, assess_query_risk
from app.analysis.schemas import AnalysisRequest
from app.analysis.semantic import SemanticModelService, build_field_map
from app.analysis.structure import ConfiguredTable, parse_structure, schema_prompt
from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.billing import metering
from app.billing.entities import SOURCE_ANALYSIS
from app.models.adapters import ModelAdapter
from app.models.entities import Model
from app.models.service import ModelService
from app.models.types import (
    ModelMessage,
    ModelRequest,
    SamplingParams,
    ToolCallDelta,
    ToolSpec,
    Usage,
)
from app.runtime.types import RunEvent
from app.settings import Settings

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = (
    '你是企业数据分析助手。你只能基于当前授权表回答问题。必须遵守：'
    '1. 需要事实数据时必须调用 query_data，不得编造数字。'
    '2. SQL 只能是 SELECT 或 WITH，只能使用下方真实表名和真实字段名。'
    '3. 默认控制结果规模，明细查询不超过 200 行；优先聚合后再查询。'
    '4. query_data 的 chartType 只能使用 auto、bar、line、pie、none。'
    '5. 查询完成后用简洁中文总结关键结论，不要在正文重复完整表格或 ECharts JSON。'
    '6. 遇到“今天、本月、最近”等相对时间，先调用 get_current_time。'
    '\n\n授权表结构：\n'
)

_NO_PARAMS: dict[str, Any] = {
    'type': 'object', 'properties': {}, 'additionalProperties': False,
}

TOOLS = (
    ToolSpec(
        name='query_data',
        description='对用户已授权的表执行只读 SQL，并生成表格与可选图表',
        parameters={
            'type': 'object',
            'properties': {
                'sql': {'type': 'string', 'description': '必须是只读 SELECT/WITH 查询，使用真实表名和字段名'},
                'title': {'type': 'string', 'description': '结果标题，使用简短中文'},
                'chartType': {'type': 'string', 'description': '图表类型：auto、bar、line、pie、none'},
            },
            'required': ['sql'],
            'additionalProperties': False,
        },
    ),
    ToolSpec(
        name='inspect_selected_tables',
        description='重新查看当前已选择且允许 AI 检索的表结构',
        parameters=_NO_PARAMS,
    ),
    ToolSpec(
        name='get_current_time',
        description='获取当前系统时间，用于处理今天、本月、最近等相对时间问题',
        parameters=_NO_PARAMS,
    ),
)


@dataclass
class PreparedAnalysis:
    """Everything the stream needs; the DB session is already closed here."""

    run_id: str
    conversation_id: str
    model_name: str
    question: str
    spec: ConnectionSpec
    adapter: ModelAdapter
    client: httpx.AsyncClient
    tables: list[ConfiguredTable]
    schema_prompt: str
    allowed_tables: frozenset[str]
    allowed_schemas: frozenset[str] | None
    principal: Principal
    datasource_id: str
    semantic_revision_id: str | None = None
    sensitive_columns: frozenset[str] = frozenset()
    review_required: bool = False


@dataclass(frozen=True)
class _QueryExecution:
    sql: str
    title: str
    chart_type: str
    result: QueryResult


def _parse_arguments(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _string(value: Any) -> str:
    return value if isinstance(value, str) else ''


class AnalysisService:
    def __init__(
        self,
        settings: Settings,
        datasources: DatasourceService | None = None,
        models: ModelService | None = None,
        executor: SqlExecutor | None = None,
        database=None,
        reviews: QueryReviewService | None = None,
        semantics: SemanticModelService | None = None,
    ):
        self.settings = settings
        self.datasources = datasources or DatasourceService(settings)
        self.models = models or ModelService(settings)
        self.executor = executor or self.datasources.executor
        self.database = database
        self.reviews = reviews or QueryReviewService(settings)
        self.semantics = semantics or SemanticModelService(settings)
        self.client_factory = lambda: httpx.AsyncClient()  # noqa: E731

    async def prepare(
        self, db: AsyncSession, principal: Principal, body: AnalysisRequest,
    ) -> PreparedAnalysis:
        question = body.question.strip()
        if not body.datasource_id.strip() or not question or not body.table_names:
            raise PlatformError('COMMON_400', '数据源、问题与数据表均不能为空', 400)

        datasource = await db.scalar(select(Datasource).where(
            Datasource.id == body.datasource_id,
            Datasource.organization_id == principal.organization_id,
        ))
        if datasource is None or not datasource.enabled:
            raise PlatformError('COMMON_400', '数据源不存在或已停用', 400)

        requested = {
            name.strip() for name in body.table_names if name and name.strip()
        }
        selected = [
            table for table in parse_structure(datasource.structure_json)
            if table.source_name in requested
        ]
        if not selected or len(selected) != len(requested):
            raise PlatformError('COMMON_400', '选择中包含未导入或未启用的表', 400)

        semantic_revision_id: str | None = None
        sensitive_columns: frozenset[str] = frozenset()
        if body.semantic_model_id:
            model = await self.semantics.load(
                db, principal, body.semantic_model_id.strip(),
            )
            if model.datasource_id != datasource.id or model.status != 'ACTIVE':
                raise PlatformError(
                    'ANALYSIS_SEMANTIC_INVALID', '语义模型不属于该数据源或已停用', 400,
                )
            definition, revision = await self.semantics.current_definition(db, model)
            if revision is None:
                raise PlatformError('ANALYSIS_SEMANTIC_INVALID', '语义模型没有可用版本', 400)
            field_map = build_field_map(
                definition, parse_structure(datasource.structure_json),
            )
            sensitive_columns = frozenset(
                ref.column for ref in field_map.values() if ref.sensitive
            )
            semantic_revision_id = revision.id

        model_row = await self._resolve_model(db, principal, body.model_id)
        spec = await self.datasources.connection_spec(db, datasource)
        client = self.client_factory()
        try:
            adapter = await self.models.adapter(db, model_row, client)
        except Exception:
            await client.aclose()
            raise

        schema = datasource.schema_name.strip()
        return PreparedAnalysis(
            run_id=uuid4().hex,
            conversation_id=(body.conversation_id or '').strip()
            or f'analysis-{uuid4().hex}',
            model_name=model_row.model,
            question=question,
            spec=spec,
            adapter=adapter,
            client=client,
            tables=selected,
            schema_prompt=schema_prompt(selected),
            allowed_tables=frozenset(table.source_name for table in selected),
            allowed_schemas=frozenset({schema}) if schema else None,
            principal=principal,
            datasource_id=datasource.id,
            semantic_revision_id=semantic_revision_id,
            sensitive_columns=sensitive_columns,
            review_required=bool(body.review_required),
        )

    async def draft_sql(self, prepared: PreparedAnalysis) -> tuple[str, str, str]:
        """Ask the model for one SQL statement without executing it or returning rows."""
        messages: list[ModelMessage] = [
            ModelMessage('system', SYSTEM_PROMPT + prepared.schema_prompt),
            ModelMessage('user', prepared.question),
        ]
        calls: dict[int, dict[str, str]] = {}
        try:
            with metering.metering_context(
                organization_id=prepared.principal.organization_id,
                run_id=prepared.run_id,
                principal_id=prepared.principal.subject_id,
                source=SOURCE_ANALYSIS,
                scene='ANALYSIS',
            ):
                async for chunk in prepared.adapter.stream(ModelRequest(
                    messages=messages, tools=TOOLS, sampling=SamplingParams(),
                )):
                    if chunk.type == 'TOOL_DELTA' and chunk.tool_call is not None:
                        self._accumulate(calls, chunk.tool_call)
        finally:
            await prepared.client.aclose()
        for call in calls.values():
            if call['name'] != 'query_data':
                continue
            values = _parse_arguments(call['arguments'])
            sql = _string(values.get('sql')).strip()
            if sql:
                return (
                    sql,
                    _string(values.get('title')).strip(),
                    _string(values.get('chartType')).strip() or 'auto',
                )
        raise PlatformError(
            'ANALYSIS_SQL_REQUIRED', '模型未生成可审核的 SQL，请提供 SQL 或调整问题', 422,
        )

    async def _resolve_model(
        self, db: AsyncSession, principal: Principal, model_id: str | None,
    ) -> Model:
        row = None
        if model_id and model_id.strip():
            try:
                row = await self.models.load(db, principal, model_id.strip())
            except PlatformError:
                row = None
        if row is None:
            row = await db.scalar(select(Model).where(
                Model.organization_id == principal.organization_id,
                Model.type.in_(('CHAT', 'REASONING')),
            ).order_by(Model.create_time.asc(), Model.id).limit(1))
        if row is None:
            raise PlatformError('MODEL_NOT_FOUND', '没有可用的对话模型', 400)
        return row

    async def stream(self, prepared: PreparedAnalysis):  # noqa: C901 - explicit tool loop
        seq = 0

        def event(type_: str, payload: dict[str, Any]) -> RunEvent:
            nonlocal seq
            seq += 1
            return RunEvent(
                run_id=prepared.run_id, seq=seq, type=type_, payload=payload,
            )

        try:
            yield event('message.start', {
                'role': 'assistant', 'model': prepared.model_name,
            })
            yield event('log.delta', {
                'message': '已加载授权表结构',
                'phase': 'analysis.schema.loaded',
                'status': 'completed',
                'type': 'log',
                'detail': {'table_count': len(prepared.tables)},
            })

            messages: list[ModelMessage] = [
                ModelMessage('system', SYSTEM_PROMPT + prepared.schema_prompt),
                ModelMessage('user', prepared.question),
            ]
            usage: Usage | None = None
            finish_reason = 'stop'
            executed = 0

            while True:
                calls: dict[int, dict[str, str]] = {}
                text_parts: list[str] = []
                with metering.metering_context(
                    organization_id=prepared.principal.organization_id,
                    run_id=prepared.run_id,
                    principal_id=prepared.principal.subject_id,
                    source=SOURCE_ANALYSIS,
                    scene='ANALYSIS',
                ):
                    async for chunk in prepared.adapter.stream(ModelRequest(
                        messages=messages, tools=TOOLS, sampling=SamplingParams(),
                    )):
                        if chunk.type == 'TEXT' and chunk.text:
                            text_parts.append(chunk.text)
                            yield event('message.delta', {'text': chunk.text})
                        elif chunk.type == 'TOOL_DELTA' and chunk.tool_call is not None:
                            self._accumulate(calls, chunk.tool_call)
                        elif chunk.type == 'USAGE' and chunk.usage is not None:
                            usage = chunk.usage
                        elif chunk.type == 'FINISH' and chunk.finish_reason:
                            finish_reason = chunk.finish_reason
                if not calls:
                    break

                messages.append(ModelMessage(
                    'assistant', ''.join(text_parts),
                    tool_calls=tuple({
                        'id': call['id'],
                        'type': 'function',
                        'function': {
                            'name': call['name'], 'arguments': call['arguments'],
                        },
                    } for call in calls.values()),
                ))
                for call in calls.values():
                    if executed >= self.settings.max_tool_calls:
                        yield event('error', {
                            'code': 'ANALYSIS_TOOL_LIMIT',
                            'message': '工具调用次数超过限制',
                            'status': 'failed',
                            'type': 'error',
                        })
                        return
                    executed += 1
                    arguments = call['arguments'] or '{}'
                    yield event('tool.before', {
                        'arguments': arguments,
                        'request_id': call['id'],
                        'status': 'running',
                        'tool_name': call['name'],
                        'type': 'tool',
                    })

                    execution: _QueryExecution | None = None
                    review: dict[str, Any] | None = None
                    failed = False
                    try:
                        result_text, execution, review = await self._invoke(
                            prepared, call, arguments,
                        )
                    except PlatformError as exc:
                        failed = True
                        result_text = json.dumps(
                            {'error': exc.code, 'message': exc.message},
                            ensure_ascii=False,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception('analysis tool %s failed', call['name'])
                        failed = True
                        result_text = json.dumps(
                            {'error': 'ANALYSIS_TOOL_FAILED', 'message': '工具执行失败'},
                            ensure_ascii=False,
                        )

                    yield event('tool.executed', {
                        'arguments': arguments,
                        'failed': failed,
                        'request_id': call['id'],
                        'result': result_text,
                        'status': 'failed' if failed else 'completed',
                        'tool_name': call['name'],
                        'type': 'tool',
                    })
                    if review is not None:
                        yield event('review-required', {**review, 'type': 'review-required'})
                    if not failed and execution is not None:
                        yield event('analysis.table', {
                            'columns': execution.result.columns,
                            'row_count': execution.result.row_count,
                            'rows': execution.result.rows,
                            'sql': execution.sql,
                            'title': execution.title or DEFAULT_TITLE,
                            'status': 'completed',
                            'type': 'analysis.table',
                        })
                        chart = build_chart(
                            execution.chart_type, execution.title,
                            execution.result.columns, execution.result.rows,
                        )
                        if chart:
                            yield event('analysis.echart', {
                                **chart,
                                'status': 'completed',
                                'type': 'analysis.echart',
                            })
                    messages.append(ModelMessage(
                        'tool', result_text, tool_call_id=call['id'],
                    ))

            yield event('message.completed', {
                'conversation_id': prepared.conversation_id,
                'message_id': f'analysis-message-{uuid4().hex}',
                'finish_reason': finish_reason.lower(),
                'status': 'completed',
                'usage': {
                    'prompt_tokens': usage.prompt_tokens if usage else None,
                    'completion_tokens': usage.completion_tokens if usage else None,
                    'total_tokens': usage.total_tokens if usage else None,
                },
            })
            yield event('message.stop', {'finish_reason': finish_reason.lower()})
        except PlatformError as exc:
            logger.warning('analysis stream failed: %s', exc.code)
            yield event('error', {
                'code': exc.code, 'message': exc.message,
                'status': 'failed', 'type': 'error',
            })
        except Exception:  # noqa: BLE001 - never leak upstream details to the client
            logger.exception('analysis stream crashed')
            yield event('error', {
                'code': 'ANALYSIS_STREAM_FAILED',
                'message': '智能问数执行失败',
                'status': 'failed',
                'type': 'error',
            })
        finally:
            await prepared.client.aclose()

    @staticmethod
    def _accumulate(calls: dict[int, dict[str, str]], delta: ToolCallDelta) -> None:
        entry = calls.setdefault(delta.index, {'id': '', 'name': '', 'arguments': ''})
        if delta.id:
            entry['id'] = delta.id
        if delta.name:
            entry['name'] = delta.name
        if delta.arguments:
            entry['arguments'] += delta.arguments
        if not entry['id']:
            entry['id'] = f'call_{delta.index}'

    async def _invoke(
        self, prepared: PreparedAnalysis, call: dict[str, str], arguments: str,
    ) -> tuple[str, _QueryExecution | None, dict[str, Any] | None]:
        name = call['name']
        if name == 'inspect_selected_tables':
            return prepared.schema_prompt, None, None
        if name == 'get_current_time':
            return datetime.now().astimezone().isoformat(), None, None
        if name != 'query_data':
            raise PlatformError(
                'ANALYSIS_TOOL_UNKNOWN', f'未知工具 {name}', 400,
            )

        values = _parse_arguments(arguments)
        sql = _string(values.get('sql')).strip()
        if not sql:
            raise PlatformError('COMMON_400', 'query_data 缺少 sql', 400)
        title = _string(values.get('title')).strip()
        chart_type = _string(values.get('chartType')).strip() or 'auto'

        reasons = assess_query_risk(
            sql,
            db_type=prepared.spec.db_type,
            sensitive_columns=prepared.sensitive_columns,
            force_review=prepared.review_required,
            semantic_enabled=prepared.semantic_revision_id is not None,
        )
        if reasons:
            review = await self._submit_review(prepared, sql, reasons)
            return (
                json.dumps({
                    'reviewRequired': True,
                    'reviewId': review['reviewId'],
                    'status': review['status'],
                    'risk': review['risk'],
                    'riskReasons': review['riskReasons'],
                }, ensure_ascii=False),
                None,
                review,
            )

        result = await self.executor.execute(
            prepared.spec, sql,
            allowed_tables=prepared.allowed_tables,
            allowed_schemas=prepared.allowed_schemas,
        )
        text = json.dumps({
            'columns': result.columns,
            'rowCount': result.row_count,
            'rows': result.rows,
            'truncated': result.truncated,
        }, ensure_ascii=False)
        return text, _QueryExecution(sql, title, chart_type, result), None

    async def _submit_review(
        self, prepared: PreparedAnalysis, sql: str, reasons: list[str],
    ) -> dict[str, Any]:
        """Persist a PENDING review without ever letting the datasource see the SQL."""
        if self.database is None:
            raise PlatformError(
                'ANALYSIS_REVIEW_UNAVAILABLE', '审核服务不可用，已拒绝执行查询', 503,
            )
        async with self.database.sessions.begin() as db:
            datasource = await db.get(Datasource, prepared.datasource_id)
            if datasource is None or not datasource.enabled:
                raise PlatformError('ANALYSIS_REVIEW_UNAVAILABLE', '数据源已停用', 409)
            row = await self.reviews.create_review(
                db, prepared.principal, datasource, sql,
                semantic_revision_id=prepared.semantic_revision_id,
                risk_reasons=reasons,
            )
            return {
                'reviewId': row.id,
                'status': row.status,
                'risk': 'HIGH' if reasons else 'LOW',
                'riskReasons': reasons,
                'sqlHash': row.sql_hash,
                'datasourceId': row.datasource_id,
            }
