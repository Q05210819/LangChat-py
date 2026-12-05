"""Prompt template endpoints and template-to-CHAT-application instantiation."""

from fastapi import APIRouter, Request

from app.agents.schemas import AgentInput
from app.agents.service import AgentService
from app.api.errors import PlatformError, ok
from app.auth.router import DB, Current
from app.prompts.schemas import PromptInput, PromptInstantiateInput
from app.prompts.service import PromptService
from app.settings import Settings

router = APIRouter(prefix='/api/v1/aigc/prompts', tags=['prompts'])


def service(request: Request) -> PromptService:
    return PromptService()


def agent_service(request: Request) -> AgentService:
    settings: Settings = request.app.state.settings
    return AgentService(settings)


@router.get('')
async def list_prompts(db: DB, current: Current, request: Request):
    prompts = service(request)
    rows = await prompts.list(db, current.principal)
    return ok([await prompts.dto(db, row) for row in rows])


@router.get('/{prompt_id}')
async def get_prompt(prompt_id: str, db: DB, current: Current, request: Request):
    prompts = service(request)
    row = await prompts.load_visible(db, current.principal, prompt_id)
    return ok(await prompts.dto(db, row))


@router.post('')
async def create_prompt(
    body: PromptInput, db: DB, current: Current, request: Request,
):
    prompts = service(request)
    row = await prompts.create(db, current.principal, body)
    return ok(await prompts.dto(db, row))


@router.put('/{prompt_id}')
async def update_prompt(
    prompt_id: str, body: PromptInput, db: DB, current: Current, request: Request,
):
    prompts = service(request)
    row = await prompts.update(db, current.principal, prompt_id, body)
    return ok(await prompts.dto(db, row))


@router.delete('/{prompt_id}')
async def delete_prompt(prompt_id: str, db: DB, current: Current, request: Request):
    await service(request).delete(db, current.principal, prompt_id)
    return ok(True)


@router.get('/{prompt_id}/revisions')
async def list_revisions(prompt_id: str, db: DB, current: Current, request: Request):
    return ok(await service(request).revisions(db, current.principal, prompt_id))


@router.post('/{prompt_id}/instantiate')
async def instantiate_prompt(
    prompt_id: str, body: PromptInstantiateInput, db: DB, current: Current,
    request: Request,
):
    prompts = service(request)
    row = await prompts.load_visible(db, current.principal, prompt_id)
    revision = await prompts.current_revision(db, row)
    app_type = (body.app_type or 'CHAT').strip().upper()
    if app_type not in ('CHAT', 'WORKFLOW', 'AGENTIC'):
        raise PlatformError('COMMON_400', f'未知应用类型 {app_type}', 400)
    if app_type != 'CHAT' and not body.workflow_revision_id:
        raise PlatformError(
            'WORKFLOW_REVISION_REQUIRED',
            '工作流/智能体型应用需要已发布的工作流版本',
            400,
        )
    import json

    from app.prompts.service import render

    variables = json.loads(revision.variables_json or '[]')
    rendered = render(revision.content, variables, body.variables)
    visibility = (body.visibility or row.visibility or 'PRIVATE').strip().upper()
    if visibility not in ('PRIVATE', 'ORG'):
        raise PlatformError('COMMON_400', '未知可见范围', 400)
    agent = await agent_service(request).create(
        db,
        current.principal,
        AgentInput(
            agent_name=body.name or row.name,
            system_prompt=rendered,
            visibility=visibility,
            status='DRAFT',
            app_type=app_type,
            workflow_revision_id=body.workflow_revision_id,
            template_revision_id=revision.id,
        ),
    )
    return ok(agent_service(request).dto(agent))
