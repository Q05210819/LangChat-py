from fastapi import APIRouter, Request

from app.agents.api_keys import AgentApiKeyInput, AgentApiKeyService, AgentApiKeyUpdate
from app.agents.conversations import message_dto
from app.agents.schemas import AgentInput
from app.agents.service import AgentService
from app.api.errors import ok
from app.auth.router import DB, Current

router = APIRouter(prefix='/api/v1/aigc/agents', tags=['agents'])


def service(request: Request) -> AgentService:
    return AgentService(request.app.state.settings)


def key_service(request: Request) -> AgentApiKeyService:
    return AgentApiKeyService(request.app.state.settings, request.app.state.database)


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


# Application API keys. The raw value is returned once, at creation; the list is masked
# and the dedicated secret endpoint is the only way to read it back (owner only).

@router.get('/{agent_id}/api-keys')
async def list_api_keys(agent_id: str, db: DB, current: Current, request: Request):
    return ok(await key_service(request).list(db, current.principal, agent_id))


@router.post('/{agent_id}/api-keys')
async def create_api_key(
    agent_id: str, body: AgentApiKeyInput, db: DB, current: Current, request: Request,
):
    keys = key_service(request)
    row, raw = await keys.create(db, current.principal, agent_id, body)
    return ok(keys.dto(row).model_copy(update={'api_key': raw}))


@router.put('/api-keys/{key_id}')
async def update_api_key(
    key_id: str, body: AgentApiKeyUpdate, db: DB, current: Current, request: Request,
):
    await key_service(request).update(db, current.principal, key_id, body)
    return ok(True)


@router.delete('/api-keys/{key_id}')
async def delete_api_key(key_id: str, db: DB, current: Current, request: Request):
    await key_service(request).delete(db, current.principal, key_id)
    return ok(True)


@router.get('/api-keys/{key_id}/secret')
async def api_key_secret(key_id: str, db: DB, current: Current, request: Request):
    raw = await key_service(request).secret(db, current.principal, key_id)
    return ok({'apiKey': raw})


@router.get('/api-keys/{key_id}/messages')
async def api_key_messages(key_id: str, db: DB, current: Current, request: Request):
    rows = await key_service(request).messages(db, current.principal, key_id)
    return ok([message_dto(row) for row in rows])
