"""Datasource management and the natural-language analysis HTTP contract.

Datasource reads stay open to every authenticated member so users can pick a data source
when asking questions; mutations and connection attempts require ``aigc:datasource:list``.
The stream endpoint resolves identity and prepares the run in short sessions, so no
database transaction is held while SSE events are being produced.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.analysis.reviews import REVIEW_PERMISSION, assess_query_risk
from app.analysis.schemas import (
    AnalysisRequest,
    ConnectionInput,
    ConnectorInput,
    ConnectorInvokeInput,
    DatasourceInput,
    QueryApproveInput,
    QueryExecuteInput,
    QueryPrepareInput,
    QueryRejectInput,
    SemanticModelInput,
    SemanticValidateInput,
    StructureInput,
)
from app.analysis.semantic import build_field_map
from app.analysis.service import AnalysisService
from app.analysis.structure import parse_structure
from app.api.errors import PlatformError, ok
from app.api.sse import platform_sse
from app.auth import service as auth_service
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.auth.service import Identity
from app.tenancy.context import set_context

router = APIRouter(prefix='/api/v1/datasources', tags=['datasources'])
analysis_router = APIRouter(prefix='/api/v1/core/data-analysis', tags=['data-analysis'])
reviews_router = APIRouter(prefix='/api/v1/query-reviews', tags=['query-reviews'])

_PERMISSION = 'aigc:datasource:list'


def service(request: Request):
    return request.app.state.datasource_service


def analysis_service(request: Request) -> AnalysisService:
    return request.app.state.analysis_service


def semantic_service(request: Request):
    return request.app.state.semantic_service


def review_service(request: Request):
    return request.app.state.query_review_service


def connector_service(request: Request):
    return request.app.state.business_connector_service


@router.get('')
async def list_datasources(db: DB, current: Current, request: Request):
    rows = await service(request).list(db, current.principal)
    return ok([service(request).dto(row) for row in rows])


@router.post('/test')
async def test_connection(body: ConnectionInput, current: Current, request: Request):
    require_permission(current.principal, _PERMISSION)
    return ok(await service(request).test_connection(body))


@router.get('/{datasource_id}')
async def get_datasource(datasource_id: str, db: DB, current: Current, request: Request):
    row = await service(request).load(db, current.principal, datasource_id)
    return ok(service(request).dto(row))


@router.post('')
async def create_datasource(
    body: DatasourceInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    row = await service(request).create(db, current.principal, body)
    return ok(service(request).dto(row))


@router.put('/{datasource_id}')
async def update_datasource(
    datasource_id: str, body: DatasourceInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    row = await service(request).update(db, current.principal, datasource_id, body)
    return ok(service(request).dto(row))


@router.delete('/{datasource_id}')
async def delete_datasource(
    datasource_id: str, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    await service(request).delete(db, current.principal, datasource_id)
    return ok(True)


@router.post('/{datasource_id}/introspect')
async def introspect_datasource(
    datasource_id: str, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    tables = await service(request).introspect(db, current.principal, datasource_id)
    return ok({'tables': tables})


@router.get('/{datasource_id}/structure')
async def get_structure(
    datasource_id: str, db: DB, current: Current, request: Request,
):
    structure = await service(request).structure(db, current.principal, datasource_id)
    return ok({'structureJson': structure})


@router.put('/{datasource_id}/structure')
async def save_structure(
    datasource_id: str, body: StructureInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    structure = await service(request).save_structure(
        db, current.principal, datasource_id, body.structure_json,
    )
    return ok({'structureJson': structure})


# --------------------------------------------------------------------------- #
# WS9 semantic models
# --------------------------------------------------------------------------- #
async def _semantic_context(
    db, principal, datasource, semantic_model_id: str | None, semantics,
) -> tuple[str | None, frozenset[str]]:
    """Resolve an authorised semantic revision and the columns it marks sensitive."""
    if not semantic_model_id or not semantic_model_id.strip():
        return None, frozenset()
    model = await semantics.load(db, principal, semantic_model_id.strip())
    if model.datasource_id != datasource.id or model.status != 'ACTIVE':
        raise PlatformError(
            'ANALYSIS_SEMANTIC_INVALID', '语义模型不属于该数据源或已停用', 400,
        )
    definition, revision = await semantics.current_definition(db, model)
    if revision is None:
        raise PlatformError('ANALYSIS_SEMANTIC_INVALID', '语义模型没有可用版本', 400)
    field_map = build_field_map(definition, parse_structure(datasource.structure_json))
    sensitive = frozenset(ref.column for ref in field_map.values() if ref.sensitive)
    return revision.id, sensitive


async def _semantic_dto(db, semantics, model) -> dict:
    definition, revision = await semantics.current_definition(db, model)
    return {
        'id': model.id,
        'datasourceId': model.datasource_id,
        'name': model.name,
        'status': model.status,
        'currentRevisionId': model.current_revision_id,
        'revisionNo': revision.revision_no if revision else None,
        'definitionHash': revision.definition_hash if revision else None,
        'definition': definition,
        'creator': model.creator,
        'updater': model.updater,
        'createTime': model.create_time,
        'updateTime': model.update_time,
    }


@router.get('/{datasource_id}/semantic-models')
async def list_semantic_models(
    datasource_id: str, db: DB, current: Current, request: Request,
):
    datasource = await service(request).load(db, current.principal, datasource_id)
    semantics = semantic_service(request)
    rows = await semantics.list(db, current.principal, datasource.id)
    return ok([await _semantic_dto(db, semantics, row) for row in rows])


@router.post('/{datasource_id}/semantic-models')
async def create_semantic_model(
    datasource_id: str, body: SemanticModelInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    datasource = await service(request).load(db, current.principal, datasource_id)
    semantics = semantic_service(request)
    row = await semantics.create(
        db, current.principal, datasource, body.name, body.definition,
    )
    return ok(await _semantic_dto(db, semantics, row))


@router.put('/{datasource_id}/semantic-models/{model_id}')
async def add_semantic_revision(
    datasource_id: str, model_id: str, body: SemanticModelInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    datasource = await service(request).load(db, current.principal, datasource_id)
    semantics = semantic_service(request)
    model = await semantics.load(db, current.principal, model_id)
    if model.datasource_id != datasource.id:
        raise PlatformError('COMMON_404', '语义模型不存在', 404)
    await semantics.add_revision(db, current.principal, datasource, model, body.definition)
    return ok(await _semantic_dto(db, semantics, model))


@router.post('/{datasource_id}/semantic-models/{model_id}/validate')
async def validate_semantic_model(
    datasource_id: str, model_id: str, body: SemanticValidateInput, db: DB,
    current: Current, request: Request,
):
    datasource = await service(request).load(db, current.principal, datasource_id)
    semantics = semantic_service(request)
    model = await semantics.load(db, current.principal, model_id)
    if model.datasource_id != datasource.id:
        raise PlatformError('COMMON_404', '语义模型不存在', 404)
    definition = body.definition
    if definition is None:
        definition, _ = await semantics.current_definition(db, model)
    valid, errors = semantics.validate(datasource, definition)
    return ok({'valid': valid, 'errors': errors})


# --------------------------------------------------------------------------- #
# WS9 query review preparation
# --------------------------------------------------------------------------- #
@router.post('/{datasource_id}/query/prepare')
async def prepare_query(
    datasource_id: str, body: QueryPrepareInput, db: DB,
    current: Current, request: Request,
):
    datasource = await service(request).load(db, current.principal, datasource_id)
    semantics = semantic_service(request)
    revision_id, sensitive = await _semantic_context(
        db, current.principal, datasource, body.semantic_model_id, semantics,
    )
    sql = (body.sql or '').strip()
    if not sql:
        if not body.question:
            raise PlatformError('COMMON_400', '请提供 SQL 或自然语言问题', 400)
        prepared = await analysis_service(request).prepare(db, current.principal, AnalysisRequest(
            datasource_id=datasource.id,
            model_id=body.model_id,
            question=body.question,
            table_names=body.table_names,
            semantic_model_id=body.semantic_model_id,
            review_required=body.review_required,
        ))
        sql, _title, _chart = await analysis_service(request).draft_sql(prepared)
    reasons = assess_query_risk(
        sql,
        db_type=datasource.db_type,
        sensitive_columns=sensitive,
        force_review=body.review_required,
        semantic_enabled=revision_id is not None,
    )
    review = await review_service(request).create_review(
        db, current.principal, datasource, sql,
        semantic_revision_id=revision_id,
        bind_params=body.bind_params or None,
        idempotency_scope=body.idempotency_scope,
        risk_reasons=reasons,
    )
    return ok(review_service(request).dto(review))


@reviews_router.get('')
async def list_reviews(
    db: DB, current: Current, request: Request, status: str | None = None,
):
    rows = await review_service(request).list(
        db, current.principal, status=status,
    )
    return ok([review_service(request).dto(row) for row in rows])


@reviews_router.get('/{review_id}')
async def get_review(review_id: str, db: DB, current: Current, request: Request):
    row = await review_service(request).load(db, current.principal, review_id)
    return ok(review_service(request).dto(row))


@reviews_router.post('/{review_id}/approve')
async def approve_review(
    review_id: str, body: QueryApproveInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, REVIEW_PERMISSION)
    row = await review_service(request).approve(
        db, current.principal, review_id,
        decision_note=body.decision_note, approved_hash=body.approved_hash,
    )
    return ok(review_service(request).dto(row))


@reviews_router.post('/{review_id}/reject')
async def reject_review(
    review_id: str, body: QueryRejectInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, REVIEW_PERMISSION)
    row = await review_service(request).reject(
        db, current.principal, review_id, decision_note=body.decision_note,
    )
    return ok(review_service(request).dto(row))


@reviews_router.post('/{review_id}/execute')
async def execute_review(
    review_id: str, body: QueryExecuteInput, db: DB,
    current: Current, request: Request,
):
    if not body.idempotency_key.strip():
        raise PlatformError('COMMON_400', 'idempotencyKey 不能为空', 400)
    result = await review_service(request).execute(
        db, current.principal, review_id,
        idempotency_key=body.idempotency_key.strip(),
    )
    payload = {
        'executionId': result.execution_id,
        'status': result.status,
        'reused': result.reused,
    }
    if result.result is not None:
        payload['result'] = {
            'columns': result.result.columns,
            'rows': result.result.rows,
            'rowCount': result.result.row_count,
            'truncated': result.result.truncated,
        }
    return ok(payload)


# --------------------------------------------------------------------------- #
# WS9 business connectors
# --------------------------------------------------------------------------- #
@router.get('/{datasource_id}/business-connectors')
async def list_connectors(
    datasource_id: str, db: DB, current: Current, request: Request,
):
    rows = await connector_service(request).list(db, current.principal, datasource_id)
    return ok([connector_service(request).dto(row) for row in rows])


@router.post('/{datasource_id}/business-connectors')
async def create_connector(
    datasource_id: str, body: ConnectorInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    row = await connector_service(request).create(
        db, current.principal, datasource_id, body,
    )
    return ok(connector_service(request).dto(row))


@router.put('/{datasource_id}/business-connectors/{connector_id}')
async def update_connector(
    datasource_id: str, connector_id: str, body: ConnectorInput, db: DB,
    current: Current, request: Request,
):
    require_permission(current.principal, _PERMISSION)
    row = await connector_service(request).update(
        db, current.principal, datasource_id, connector_id, body,
    )
    return ok(connector_service(request).dto(row))


@router.post('/{datasource_id}/business-connectors/{connector_id}/invoke')
async def invoke_connector(
    datasource_id: str, connector_id: str, body: ConnectorInvokeInput, db: DB,
    current: Current, request: Request,
):
    await service(request).load(db, current.principal, datasource_id)
    result = await connector_service(request).invoke(
        db, current.principal, connector_id, body.operation_key, body.params,
    )
    return ok(result)


@analysis_router.get('/catalog')
async def catalog(db: DB, current: Current, request: Request):
    return ok(await service(request).catalog(db, current.principal))


async def stream_identity(request: Request) -> Identity:
    # A streaming response must not keep a database transaction open for its lifetime.
    async with request.app.state.database.sessions() as db:
        identity = await auth_service.authenticate(
            db, request.headers.get('Authorization'), request.app.state.settings,
        )
    set_context(identity.principal.organization_id, identity.principal.account_id or '')
    return identity


StreamCurrent = Annotated[Identity, Depends(stream_identity)]


@analysis_router.post('/chat/stream')
async def chat_stream(body: AnalysisRequest, request: Request, current: StreamCurrent):
    service_ = analysis_service(request)
    async with request.app.state.database.sessions() as db:
        prepared = await service_.prepare(db, current.principal, body)
    return StreamingResponse(
        platform_sse(service_.stream(prepared)),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
