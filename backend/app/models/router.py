from fastapi import APIRouter, Request

from app.api.errors import ok
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.models.schemas import ModelInput
from app.models.service import ModelService

router = APIRouter(prefix='/api/v1/aigc/models', tags=['models'])


def service(request: Request) -> ModelService:
    return ModelService(request.app.state.settings)


@router.get('')
async def list_models(db: DB, current: Current, request: Request):
    # Every authenticated organization member may read the catalog when building an agent.
    rows = await service(request).list(db, current.principal)
    return ok([service(request).dto(row) for row in rows])


@router.get('/{model_id}')
async def get_model(model_id: str, db: DB, current: Current, request: Request):
    row = await service(request).load(db, current.principal, model_id)
    return ok(service(request).dto(row))


@router.post('')
async def create_model(body: ModelInput, db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:model:list')
    await service(request).create(db, current.principal, body)
    return ok(True)


@router.put('/{model_id}')
async def update_model(
    model_id: str, body: ModelInput, db: DB, current: Current, request: Request,
):
    require_permission(current.principal, 'aigc:model:list')
    await service(request).update(db, current.principal, model_id, body)
    return ok(True)


@router.delete('/{model_id}')
async def delete_model(model_id: str, db: DB, current: Current, request: Request):
    require_permission(current.principal, 'aigc:model:list')
    await service(request).delete(db, current.principal, model_id)
    return ok(True)
