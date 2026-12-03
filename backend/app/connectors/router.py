"""Connector endpoints (WS2).

Connector management is owner/org scoped (like prompts and skills); the independent
control is the per-operation ``enabled``/``approvalRequired`` allowlist. No endpoint ever
returns a credential value: only opaque ``credentialId`` references.
"""

from fastapi import APIRouter, Request

from app.api.errors import ok
from app.auth.router import DB, Current
from app.connectors.schemas import (
    A2APeerInput,
    CustomToolInput,
    OpenApiConnectorInput,
    OpenApiOperationUpdate,
)
from app.connectors.service import ConnectorService

router = APIRouter(prefix='/api/v1/aigc', tags=['connectors'])


def service(request: Request) -> ConnectorService:
    return request.app.state.connector_service


# -- OpenAPI connectors ----------------------------------------------------------------


@router.get('/connectors/openapi')
async def list_openapi_connectors(db: DB, current: Current, request: Request):
    return ok(await service(request).list_connectors(db, current.principal))


@router.post('/connectors/openapi')
async def create_openapi_connector(
    body: OpenApiConnectorInput, db: DB, current: Current, request: Request,
):
    connectors = service(request)
    row = await connectors.create_connector(db, current.principal, body)
    return ok(await connectors.connector_dto(db, row))


@router.get('/connectors/openapi/{connector_id}')
async def get_openapi_connector(
    connector_id: str, db: DB, current: Current, request: Request,
):
    return ok(await service(request).get_connector(db, current.principal, connector_id))


@router.delete('/connectors/openapi/{connector_id}')
async def delete_openapi_connector(
    connector_id: str, db: DB, current: Current, request: Request,
):
    await service(request).delete_connector(db, current.principal, connector_id)
    return ok(True)


@router.post('/connectors/openapi/{connector_id}/discover')
async def discover_openapi_connector(
    connector_id: str, db: DB, current: Current, request: Request,
):
    return ok(await service(request).discover(db, current.principal, connector_id))


@router.post('/connectors/openapi/{connector_id}/test')
async def test_openapi_connector(
    connector_id: str, db: DB, current: Current, request: Request,
    operation_id: str | None = None,
):
    return ok(await service(request).test_connector(
        db, current.principal, connector_id, operation_id,
    ))


@router.put('/connectors/openapi/{connector_id}/operations/{operation_key:path}')
async def update_openapi_operation(
    connector_id: str, operation_key: str, body: OpenApiOperationUpdate,
    db: DB, current: Current, request: Request,
):
    operation = await service(request).update_operation(
        db, current.principal, connector_id, operation_key, body,
    )
    return ok(ConnectorService.operation_dto(operation))


# -- custom tools ----------------------------------------------------------------------


@router.get('/custom-tools')
async def list_custom_tools(db: DB, current: Current, request: Request):
    return ok(await service(request).list_custom_tools(db, current.principal))


@router.post('/custom-tools')
async def create_custom_tool(
    body: CustomToolInput, db: DB, current: Current, request: Request,
):
    connectors = service(request)
    row = await connectors.create_custom_tool(db, current.principal, body)
    return ok(await connectors.custom_dto(db, row))


@router.get('/custom-tools/{tool_id}')
async def get_custom_tool(tool_id: str, db: DB, current: Current, request: Request):
    return ok(await service(request).get_custom_tool(db, current.principal, tool_id))


@router.put('/custom-tools/{tool_id}')
async def update_custom_tool(
    tool_id: str, body: CustomToolInput, db: DB, current: Current, request: Request,
):
    connectors = service(request)
    row = await connectors.update_custom_tool(db, current.principal, tool_id, body)
    return ok(await connectors.custom_dto(db, row))


@router.delete('/custom-tools/{tool_id}')
async def delete_custom_tool(tool_id: str, db: DB, current: Current, request: Request):
    await service(request).delete_custom_tool(db, current.principal, tool_id)
    return ok(True)


# -- A2A peers -------------------------------------------------------------------------


@router.get('/a2a/peers')
async def list_a2a_peers(db: DB, current: Current, request: Request):
    return ok(await service(request).list_peers(db, current.principal))


@router.post('/a2a/peers')
async def create_a2a_peer(
    body: A2APeerInput, db: DB, current: Current, request: Request,
):
    connectors = service(request)
    row = await connectors.create_peer(db, current.principal, body)
    return ok(await connectors.peer_dto(db, row))


@router.get('/a2a/peers/{peer_id}')
async def get_a2a_peer(peer_id: str, db: DB, current: Current, request: Request):
    return ok(await service(request).get_peer(db, current.principal, peer_id))


@router.post('/a2a/peers/{peer_id}/discover')
async def discover_a2a_peer(peer_id: str, db: DB, current: Current, request: Request):
    return ok(await service(request).discover_peer(db, current.principal, peer_id))


@router.delete('/a2a/peers/{peer_id}')
async def delete_a2a_peer(peer_id: str, db: DB, current: Current, request: Request):
    await service(request).delete_peer(db, current.principal, peer_id)
    return ok(True)
