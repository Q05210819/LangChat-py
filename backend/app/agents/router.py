from fastapi import APIRouter, Request

from app.agents.schemas import AgentInput
from app.agents.service import AgentService
from app.api.errors import ok
from app.auth.router import DB, Current

router = APIRouter(prefix='/api/v1/aigc/agents', tags=['agents'])


def service(request: Request) -> AgentService:
    return AgentService(request.app.state.settings)


@router.get('')
async def list_agents(db: DB, current: Current, request: Request):
    rows = await service(request).list(db, current.principal)
    return ok([service(request).dto(row) for row in rows])


@router.get('/{agent_id}')
async def get_agent(agent_id: str, db: DB, current: Current, request: Request):
    row = await service(request).load_visible(db, current.principal, agent_id)
    return ok(service(request).dto(row))


@router.post('')
async def create_agent(body: AgentInput, db: DB, current: Current, request: Request):
    await service(request).create(db, current.principal, body)
    return ok(True)


@router.put('/{agent_id}')
async def update_agent(
    agent_id: str, body: AgentInput, db: DB, current: Current, request: Request,
):
    await service(request).update(db, current.principal, agent_id, body)
    return ok(True)


@router.delete('/{agent_id}')
async def delete_agent(agent_id: str, db: DB, current: Current, request: Request):
    await service(request).delete(db, current.principal, agent_id)
    return ok(True)
