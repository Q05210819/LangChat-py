"""MCP server configuration endpoints.

Every endpoint requires ``aigc:mcp:list``. Header secrets are sealed at rest by the
service (encrypted with the deployment key when configured) and are always returned
masked; the real values are only decrypted for the run-time connector and are never
copied into run events or model messages.
"""

from fastapi import APIRouter, Depends, Request

from app.api.errors import ok
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.features.gate import require_feature
from app.mcp.schemas import McpInput
from app.mcp.service import McpService

router = APIRouter(
    prefix='/api/v1/aigc/mcp', tags=['mcp'],
    dependencies=[Depends(require_feature('mcp'))],
)


def service(request: Request) -> McpService:
    return request.app.state.mcp_service


@router.get('')
async def list_mcp(db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:mcp:list')
    svc = service(request)
    rows = await svc.list(db, current.principal)
    return ok([svc.dto(row) for row in rows])


@router.get('/{server_id}')
async def get_mcp(server_id: str, db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:mcp:list')
    svc = service(request)
    return ok(svc.dto(await svc.load(db, current.principal, server_id)))


@router.post('')
async def create_mcp(body: McpInput, db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:mcp:list')
    await service(request).create(db, current.principal, body)
    return ok(True)


@router.put('/{server_id}')
async def update_mcp(
    server_id: str, body: McpInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, 'aigc:mcp:list')
    await service(request).update(db, current.principal, server_id, body)
    return ok(True)


@router.delete('/{server_id}')
async def delete_mcp(server_id: str, db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:mcp:list')
    await service(request).delete(db, current.principal, server_id)
    return ok(True)
