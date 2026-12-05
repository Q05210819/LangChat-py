"""Agent lifecycle, visibility rules and immutable revision snapshots.

Visibility and status are independent axes: sharing an agent (``visibility=ORG``) never
changes whether it is runnable, and enabling it never widens its audience. A revision is
appended on every successful create/update; existing rows are never mutated.
"""

import json
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import APP_TYPES, Agent, AgentRevision
from app.agents.schemas import AgentDTO, AgentInput
from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import ResourceRef, authorize, register_resource
from app.auth.principal import Principal
from app.knowledge.entities import KnowledgeBase
from app.mcp.entities import McpServer
from app.models.entities import Model
from app.models.service import ModelService
from app.prompts.entities import PromptTemplate, PromptTemplateRevision
from app.settings import Settings
from app.skills.entities import Skill
from app.workflows.entities import Workflow, WorkflowRevision

register_resource('agent', Agent)
register_resource('knowledge', KnowledgeBase)

STATUSES = frozenset({'DRAFT', 'ENABLED', 'PUBLISHED', 'DISABLED'})
STATUS_ALIASES = {'ARCHIVED': 'DISABLED'}
VISIBILITIES = frozenset({'PRIVATE', 'ORG'})
RUNNABLE_STATUSES = frozenset({'ENABLED', 'PUBLISHED'})
CHAT_MODEL_TYPES = frozenset({'CHAT', 'REASONING'})


def _array_text(value, field: str) -> str:
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        text = str(value).strip()
        if not text:
            return '[]'
        try:
            items = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PlatformError('COMMON_400', f'{field} 必须是 JSON 数组', 400) from exc
    if not isinstance(items, list) or any(not isinstance(item, str) for item in items):
        raise PlatformError('COMMON_400', f'{field} 必须是字符串数组', 400)
    return json.dumps(items, ensure_ascii=False)


def _object_text(value, field: str) -> str:
    if isinstance(value, dict):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return ''
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PlatformError('COMMON_400', f'{field} 必须是 JSON 对象', 400) from exc
    if not isinstance(parsed, dict):
        raise PlatformError('COMMON_400', f'{field} 必须是 JSON 对象', 400)
    return json.dumps(parsed, ensure_ascii=False)


def _array(raw: str | None) -> list[str]:
    try:
        parsed = json.loads(raw or '[]')
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _object(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class ResolvedAgent:
    revision_id: str
    agent_id: str
    revision_no: int
    schema_version: int
    definition: dict


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


async def _primary_department(db: AsyncSession, user_id: str) -> str | None:
    return await db.scalar(select(UserDepartment.department_id).where(
        UserDepartment.user_id == user_id,
        UserDepartment.is_primary.is_(True),
    ))


async def _scoped(db: AsyncSession, principal: Principal, agent_id: str) -> Agent | None:
    return await db.scalar(select(Agent).where(
        Agent.id == agent_id,
        Agent.organization_id == principal.organization_id,
    ))


class AgentService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.models = ModelService(settings)

    def dto(self, row: Agent) -> AgentDTO:
        return AgentDTO(
            id=row.id,
            agent_name=row.agent_name,
            description=row.description,
            avatar=row.avatar,
            status=row.status,
            visibility=row.visibility,
            app_type=row.app_type or 'CHAT',
            workflow_revision_id=row.workflow_revision_id,
            system_prompt=row.system_prompt or '',
            reasoning_model_id=row.reasoning_model_id,
            knowledge_ids=row.knowledge_ids or '[]',
            skill_ids=row.skill_ids or '[]',
            mcp_ids=row.mcp_ids or '[]',
            model_config_json=row.model_config_json or '',
            welcome_message=row.welcome_message,
            default_suggestions=row.default_suggestions,
            enable_auto_suggestion=bool(row.enable_auto_suggestion),
            tags=row.tags,
            meta_json=row.meta_json,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def load_visible(self, db: AsyncSession, principal: Principal, agent_id: str) -> Agent:
        _user(principal)
        row = await db.scalar(select(Agent).where(
            Agent.id == agent_id,
            Agent.organization_id == principal.organization_id,
            await visible_predicate(db, Agent, principal, 'read', kind='agent'),
        ))
        if row is None:
            if await _scoped(db, principal, agent_id) is None:
                raise PlatformError('COMMON_404', '智能体不存在', 404)
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def load_owned(self, db: AsyncSession, principal: Principal, agent_id: str) -> Agent:
        user_id = _user(principal)
        row = await _scoped(db, principal, agent_id)
        if row is None:
            raise PlatformError('COMMON_404', '智能体不存在', 404)
        if row.owner_id != user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def list(self, db: AsyncSession, principal: Principal) -> list[Agent]:
        _user(principal)
        rows = await db.scalars(select(Agent).where(
            Agent.organization_id == principal.organization_id,
            await visible_predicate(db, Agent, principal, 'read', kind='agent'),
        ).order_by(Agent.create_time.desc(), Agent.id))
        return list(rows)

    def _validated(self, body: AgentInput, current: Agent | None) -> dict:
        values = body.model_dump(exclude_unset=True, by_alias=False)
        name = values.get('agent_name', current.agent_name if current else None)
        if not name or not str(name).strip():
            raise PlatformError('COMMON_400', 'agentName 不能为空', 400)

        for field in ('knowledge_ids', 'skill_ids', 'mcp_ids'):
            if field in values and values[field] is not None:
                values[field] = _array_text(values[field], field)
        for field in ('model_config_json', 'meta_json'):
            if field in values and values[field] is not None:
                values[field] = _object_text(values[field], field)
        if 'reasoning_model_id' in values and not values['reasoning_model_id']:
            values['reasoning_model_id'] = None

        if current is None:
            values.setdefault('status', 'DRAFT')
            values.setdefault('visibility', 'PRIVATE')
        if 'status' in values:
            status = str(values['status'] or '').strip().upper()
            status = STATUS_ALIASES.get(status, status)
            if status not in STATUSES:
                raise PlatformError('COMMON_400', f'未知智能体状态 {status}', 400)
            values['status'] = status
        if 'visibility' in values:
            visibility = str(values['visibility'] or '').strip().upper()
            if visibility not in VISIBILITIES:
                raise PlatformError('COMMON_400', f'未知可见范围 {visibility}', 400)
            values['visibility'] = visibility
        # ``template_revision_id`` is transient; it is consumed by create() and never set
        # as an Agent column.
        values.pop('template_revision_id', None)
        if 'app_type' in values and values['app_type'] is not None:
            app_type = str(values['app_type'] or '').strip().upper()
            if app_type not in APP_TYPES:
                raise PlatformError('COMMON_400', f'未知应用类型 {app_type}', 400)
            values['app_type'] = app_type
        elif current is None:
            values.setdefault('app_type', 'CHAT')
        return values

    async def _check_references(
        self, db: AsyncSession, principal: Principal, values: dict, current: Agent | None,
    ) -> None:
        model_id = values.get(
            'reasoning_model_id', current.reasoning_model_id if current else None,
        )
        if model_id:
            model = await db.scalar(select(Model).where(
                Model.id == model_id,
                Model.organization_id == principal.organization_id,
            ))
            if model is None:
                raise PlatformError('AGENT_MODEL_NOT_FOUND', '推理模型不存在', 400)
            if model.type not in CHAT_MODEL_TYPES:
                raise PlatformError('AGENT_MODEL_TYPE', '推理模型必须是对话或推理模型', 400)

        raw = values.get('knowledge_ids', current.knowledge_ids if current else '[]')
        knowledge_ids = _array(raw)
        visibility = values.get(
            'visibility', current.visibility if current else 'PRIVATE',
        )
        for knowledge_id in knowledge_ids:
            knowledge = await db.scalar(select(KnowledgeBase).where(
                KnowledgeBase.id == knowledge_id,
                KnowledgeBase.organization_id == principal.organization_id,
            ))
            if knowledge is None:
                raise PlatformError('AGENT_KB_NOT_FOUND', '知识库不存在', 400)
            await authorize(db, principal, 'use', ResourceRef('knowledge', knowledge_id))
            if visibility == 'ORG' and knowledge.visibility != 'ORG':
                raise PlatformError(
                    'AGENT_KB_SCOPE', '组织可见的智能体只能引用组织共享知识库', 400,
                )

        raw_skills = values.get('skill_ids', current.skill_ids if current else '[]')
        for skill_id in _array(raw_skills):
            skill = await db.scalar(select(Skill).where(
                Skill.id == skill_id,
                Skill.organization_id == principal.organization_id,
            ))
            if skill is None:
                raise PlatformError('AGENT_SKILL_NOT_FOUND', '技能不存在', 400)
            await authorize(db, principal, 'use', ResourceRef('skill', skill_id))
            if visibility == 'ORG' and skill.visibility != 'ORG':
                raise PlatformError(
                    'AGENT_SKILL_SCOPE', '组织可见的智能体只能引用组织共享技能', 400,
                )

        raw_mcp = values.get('mcp_ids', current.mcp_ids if current else '[]')
        for mcp_id in _array(raw_mcp):
            server = await db.scalar(select(McpServer).where(
                McpServer.id == mcp_id,
                McpServer.organization_id == principal.organization_id,
            ))
            if server is None:
                raise PlatformError('AGENT_MCP_NOT_FOUND', 'MCP 服务不存在', 400)

        await self._check_workflow(db, principal, values, current)

    async def _check_workflow(
        self, db: AsyncSession, principal: Principal, values: dict, current: Agent | None,
    ) -> None:
        """WORKFLOW/AGENTIC apps must bind a published, usable workflow revision.

        CHAT keeps working exactly as before and must not carry a workflow binding. The
        binding is a plain revision id (stored on ``aigc_agent.workflow_revision_id`` from
        migration 0013); the revision itself is immutable, so later publishes never change
        what an already-created app runs.
        """
        app_type = values.get(
            'app_type', current.app_type if current else 'CHAT',
        )
        revision_id = values.get(
            'workflow_revision_id',
            current.workflow_revision_id if current else None,
        )
        if app_type == 'CHAT':
            if revision_id:
                raise PlatformError(
                    'COMMON_400', 'CHAT 应用不能绑定工作流版本', 400,
                )
            return
        if not revision_id:
            raise PlatformError(
                'WORKFLOW_REVISION_REQUIRED',
                '工作流/智能体型应用需要已发布的工作流版本',
                400,
            )
        revision = await db.get(WorkflowRevision, revision_id)
        workflow = await db.get(Workflow, revision.workflow_id) if revision else None
        if (
            revision is None
            or workflow is None
            or workflow.organization_id != principal.organization_id
        ):
            raise PlatformError(
                'WORKFLOW_REVISION_REQUIRED', '工作流版本不存在', 400,
            )
        if workflow.status != 'PUBLISHED':
            raise PlatformError(
                'WORKFLOW_NOT_PUBLISHED', '工作流尚未发布，无法绑定', 400,
            )
        await authorize(db, principal, 'use', ResourceRef('workflow', workflow.id))

    def _definition(self, row: Agent) -> dict:
        definition = {
            'appType': row.app_type or 'CHAT',
            'workflowRevisionId': row.workflow_revision_id,
            'agentName': row.agent_name,
            'description': row.description,
            'avatar': row.avatar,
            'systemPrompt': row.system_prompt or '',
            'reasoningModelId': row.reasoning_model_id,
            'knowledgeIds': _array(row.knowledge_ids),
            'skillIds': _array(row.skill_ids),
            'mcpIds': _array(row.mcp_ids),
            'modelConfig': _object(row.model_config_json),
            'welcomeMessage': row.welcome_message,
            'defaultSuggestions': row.default_suggestions,
            'enableAutoSuggestion': bool(row.enable_auto_suggestion),
            'tags': row.tags,
            'meta': _object(row.meta_json),
        }
        template = getattr(row, '_template_meta', None)
        if template:
            definition['template'] = template
        return definition

    async def _snapshot(self, db: AsyncSession, principal: Principal, row: Agent) -> AgentRevision:
        last = await db.scalar(select(func.max(AgentRevision.revision_no)).where(
            AgentRevision.agent_id == row.id,
        ))
        revision = AgentRevision(
            organization_id=row.organization_id,
            agent_id=row.id,
            revision_no=(last or 0) + 1,
            schema_version=1,
            definition=json.dumps(self._definition(row), ensure_ascii=False),
            creator=principal.subject_id,
            create_time=now_ms(),
        )
        db.add(revision)
        await db.flush()
        return revision

    async def create(
        self, db: AsyncSession, principal: Principal, body: AgentInput,
    ) -> Agent:
        owner_id = _user(principal)
        values = self._validated(body, None)
        await self._check_references(db, principal, values, None)
        row = Agent(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await _primary_department(db, owner_id),
            creator=principal.subject_id, updater=principal.subject_id,
        )
        for key, value in values.items():
            setattr(row, key, value)
        if body.template_revision_id:
            row._template_meta = await self._template_meta(db, principal, body.template_revision_id)
        db.add(row)
        await db.flush()
        await self._snapshot(db, principal, row)
        return row

    async def _template_meta(
        self, db: AsyncSession, principal: Principal, revision_id: str,
    ) -> dict:
        revision = await db.get(PromptTemplateRevision, revision_id)
        if revision is None:
            raise PlatformError('PROMPT_TEMPLATE_NOT_FOUND', '提示词版本不存在', 400)
        template = await db.get(PromptTemplate, revision.template_id)
        if template is None or template.organization_id != principal.organization_id:
            raise PlatformError('PROMPT_TEMPLATE_NOT_FOUND', '提示词模板不存在', 400)
        return {
            'id': template.id,
            'revisionId': revision.id,
            'revisionNo': revision.revision_no,
            'promptContent': revision.content,
        }

    async def update(
        self, db: AsyncSession, principal: Principal, agent_id: str, body: AgentInput,
    ) -> Agent:
        row = await self.load_owned(db, principal, agent_id)
        values = self._validated(body, row)
        await self._check_references(db, principal, values, row)
        for key, value in values.items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        await self._snapshot(db, principal, row)
        return row

    async def delete(self, db: AsyncSession, principal: Principal, agent_id: str) -> bool:
        row = await self.load_owned(db, principal, agent_id)
        await db.execute(delete(AgentRevision).where(AgentRevision.agent_id == row.id))
        await db.delete(row)
        await db.flush()
        return True


async def resolve_agent(
    db: AsyncSession, principal: Principal, agent_id: str, revision_id: str | None = None,
) -> ResolvedAgent:
    """Resolve the runnable definition for a caller, enforcing visibility and status."""
    row = await _scoped(db, principal, agent_id)
    if row is None:
        raise PlatformError('COMMON_404', '智能体不存在', 404)
    if principal.kind == 'API_KEY':
        # A key may run only the agent it is bound to, and only while that agent is
        # runnable. Visibility never widens a key's reach.
        if f'agent:run:{row.id}' not in principal.grants:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        if row.status not in RUNNABLE_STATUSES:
            raise PlatformError('AGENT_DISABLED', '智能体未启用', 403)
        is_owner = False
    else:
        user_id = _user(principal)
        is_owner = row.owner_id == user_id
        if not is_owner and row.visibility != 'ORG':
            raise PlatformError('AUTH_403', '无权限访问', 403)
        if row.status not in RUNNABLE_STATUSES and not (
            row.status == 'DRAFT' and is_owner
        ):
            raise PlatformError('AGENT_DISABLED', '智能体未启用', 403)

    query = select(AgentRevision).where(AgentRevision.agent_id == row.id)
    if revision_id:
        query = query.where(AgentRevision.id == revision_id)
    else:
        query = query.order_by(AgentRevision.revision_no.desc()).limit(1)
    revision = await db.scalar(query)
    if revision is None:
        raise PlatformError('COMMON_404', '智能体版本不存在', 404)
    try:
        definition = json.loads(revision.definition)
    except json.JSONDecodeError as exc:
        raise PlatformError('AGENT_DEFINITION_INVALID', '智能体版本数据损坏', 500) from exc
    # Revisions written before the app-type field existed are CHAT applications.
    definition.setdefault('appType', 'CHAT')
    return ResolvedAgent(
        revision_id=revision.id,
        agent_id=row.id,
        revision_no=revision.revision_no,
        schema_version=revision.schema_version,
        definition=definition,
    )
