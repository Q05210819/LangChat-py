"""Datasource management and the natural-language analysis HTTP contract.

Datasource reads stay open to every authenticated member so users can pick a data source
when asking questions; mutations and connection attempts require ``aigc:datasource:list``.
The stream endpoint resolves identity and prepares the run in short sessions, so no
database transaction is held while SSE events are being produced.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from app.analysis.schemas import (
    AnalysisRequest,
    ConnectionInput,
    DatasourceInput,
    StructureInput,
)
from app.analysis.service import AnalysisService
from app.api.errors import ok
from app.api.sse import platform_sse
from app.auth import service as auth_service
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.auth.service import Identity

router = APIRouter(prefix='/api/v1/datasources', tags=['datasources'])
analysis_router = APIRouter(prefix='/api/v1/core/data-analysis', tags=['data-analysis'])

_PERMISSION = 'aigc:datasource:list'


def service(request: Request):
    return request.app.state.datasource_service


def analysis_service(request: Request) -> AnalysisService:
    return request.app.state.analysis_service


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


@analysis_router.get('/catalog')
async def catalog(db: DB, current: Current, request: Request):
    return ok(await service(request).catalog(db, current.principal))


async def stream_identity(request: Request) -> Identity:
    # A streaming response must not keep a database transaction open for its lifetime.
    async with request.app.state.database.sessions() as db:
        return await auth_service.authenticate(
            db, request.headers.get('Authorization'), request.app.state.settings,
        )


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
