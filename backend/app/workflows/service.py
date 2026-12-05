"""Workflow and workflow-template CRUD, pure validation and publishing.

Revisions are append-only: editing a definition inserts a new revision and repoints
``current_revision_id``. Publishing freezes nothing physically (revisions were never
mutable) but requires the revision to pass structural validation *and* reference
authorization at publish time, so a definition can never expose a knowledge base or agent
the publisher cannot use.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import Agent, AgentRevision
from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import Principal, ResourceRef, authorize
from app.settings import Settings
from app.workflows.entities import (
    WORKFLOW_STATUSES,
    WORKFLOW_VISIBILITIES,
    Workflow,
    WorkflowRevision,
    WorkflowTemplate,
    WorkflowTemplateRevision,
)
from app.workflows.schemas import (
    WorkflowDTO,
    WorkflowFromTemplateInput,
    WorkflowInput,
    WorkflowRevisionDTO,
    WorkflowTemplateDTO,
    WorkflowTemplateInput,
    WorkflowTemplateRevisionDTO,
    WorkflowValidateInput,
    WorkflowValidationDTO,
)
from app.workflows.validator import (
    WorkflowLimits,
    definition_variables,
    validate_definition,
)

TEMPLATE_STATUSES = frozenset({'DRAFT', 'PUBLISHED', 'DISABLED'})


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _bad(message: str):
    raise PlatformError('COMMON_400', message)


def _parse(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def default_definition() -> dict[str, Any]:
    return {
        'schemaVersion': 1,
        'variables': [],
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {}},
            {'id': 'end', 'type': 'end', 'config': {'inputBinding': 'nodes.start.main'}},
        ],
        'edges': [{
            'id': 'start_end',
            'from': {'nodeId': 'start', 'port': 'main'},
            'to': {'nodeId': 'end', 'port': 'input'},
        }],
    }


def _value_matches(value: Any, kind: str) -> bool:
    if kind in ('STRING', 'FILE_REF'):
        return isinstance(value, str)
    if kind == 'INTEGER':
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == 'NUMBER':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == 'BOOLEAN':
        return isinstance(value, bool)
    if kind == 'ARRAY':
        return isinstance(value, list)
    if kind == 'OBJECT':
        return isinstance(value, dict)
    return False


async def _primary_department(db: AsyncSession, user_id: str) -> str | None:
    return await db.scalar(select(UserDepartment.department_id).where(
        UserDepartment.user_id == user_id,
        UserDepartment.is_primary.is_(True),
    ))


class WorkflowService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.limits = WorkflowLimits(
            max_nodes=settings.workflow_max_nodes,
            max_edges=settings.workflow_max_edges,
            max_depth=settings.workflow_max_depth,
            max_steps=settings.workflow_max_steps,
            max_expression_depth=settings.workflow_max_expression_depth,
            max_operands=settings.workflow_max_operands,
            max_top_k=settings.workflow_max_top_k,
        )

    # ------------------------------------------------------------------ workflows

    async def dto(self, db: AsyncSession, row: Workflow) -> WorkflowDTO:
        revision = None
        if row.current_revision_id:
            revision = await db.get(WorkflowRevision, row.current_revision_id)
        return WorkflowDTO(
            id=row.id, name=row.name, description=row.description, status=row.status,
            visibility=row.visibility, current_revision_id=row.current_revision_id,
            revision_no=revision.revision_no if revision else None,
            definition=_parse(revision.definition_json) if revision else None,
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    def revision_dto(self, revision: WorkflowRevision) -> WorkflowRevisionDTO:
        return WorkflowRevisionDTO(
            id=revision.id, workflow_id=revision.workflow_id,
            revision_no=revision.revision_no, schema_version=revision.schema_version,
            definition=_parse(revision.definition_json), creator=revision.creator,
            create_time=revision.create_time,
        )

    async def _scoped(self, db: AsyncSession, principal: Principal, workflow_id: str):
        return await db.scalar(select(Workflow).where(
            Workflow.id == workflow_id,
            Workflow.organization_id == principal.organization_id,
        ))

    async def load_visible(self, db, principal, workflow_id) -> Workflow:
        _user(principal)
        row = await self._scoped(db, principal, workflow_id)
        if row is None:
            raise PlatformError('COMMON_404', '工作流不存在', 404)
        allowed = await db.scalar(select(Workflow.id).where(
            Workflow.id == workflow_id,
            await visible_predicate(db, Workflow, principal, 'read', kind='workflow'),
        ))
        if allowed is None:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def load_owned(self, db, principal, workflow_id) -> Workflow:
        user_id = _user(principal)
        row = await self._scoped(db, principal, workflow_id)
        if row is None:
            raise PlatformError('COMMON_404', '工作流不存在', 404)
        if row.owner_id != user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def list(self, db: AsyncSession, principal: Principal) -> list[Workflow]:
        _user(principal)
        rows = await db.scalars(select(Workflow).where(
            await visible_predicate(db, Workflow, principal, 'read', kind='workflow'),
        ).order_by(Workflow.create_time.desc(), Workflow.id))
        return list(rows)

    def _validated_meta(self, values: dict) -> dict:
        if 'visibility' in values and values['visibility'] is not None:
            visibility = str(values['visibility']).strip().upper()
            if visibility not in WORKFLOW_VISIBILITIES:
                _bad(f'未知可见范围 {visibility}')
            values['visibility'] = visibility
        if 'status' in values and values['status'] is not None:
            status = str(values['status']).strip().upper()
            if status not in WORKFLOW_STATUSES:
                _bad(f'未知状态 {status}')
            values['status'] = status
        return values

    async def create(
        self, db: AsyncSession, principal: Principal, body: WorkflowInput,
    ) -> Workflow:
        owner_id = _user(principal)
        values = self._validated_meta(body.model_dump(exclude_unset=True, by_alias=False))
        name = str(values.get('name') or '').strip()
        if not name:
            _bad('name 不能为空')
        definition = body.definition if body.definition is not None else default_definition()
        await self._validated_definition(db, principal, definition)
        row = Workflow(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await _primary_department(db, owner_id), name=name,
            description=values.get('description'),
            visibility=values.get('visibility', 'PRIVATE'),
            status=values.get('status', 'DRAFT'),
            creator=principal.subject_id, updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        await self._append_revision(db, principal, row, definition)
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, workflow_id: str, body: WorkflowInput,
    ) -> Workflow:
        row = await self.load_owned(db, principal, workflow_id)
        values = self._validated_meta(body.model_dump(exclude_unset=True, by_alias=False))
        if 'name' in values:
            name = str(values['name'] or '').strip()
            if not name:
                _bad('name 不能为空')
            row.name = name
        if 'description' in values:
            row.description = values['description']
        if 'visibility' in values:
            row.visibility = values['visibility']
        if 'status' in values:
            row.status = values['status']
        if body.definition is not None:
            await self._validated_definition(db, principal, body.definition)
            await self._append_revision(db, principal, row, body.definition)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete(self, db: AsyncSession, principal: Principal, workflow_id: str) -> bool:
        row = await self.load_owned(db, principal, workflow_id)
        await db.execute(delete(WorkflowRevision).where(
            WorkflowRevision.workflow_id == row.id,
        ))
        await db.delete(row)
        await db.flush()
        return True

    async def revisions(
        self, db: AsyncSession, principal: Principal, workflow_id: str,
    ) -> list[WorkflowRevisionDTO]:
        row = await self.load_visible(db, principal, workflow_id)
        rows = await db.scalars(select(WorkflowRevision).where(
            WorkflowRevision.workflow_id == row.id,
        ).order_by(WorkflowRevision.revision_no.desc()))
        return [self.revision_dto(revision) for revision in rows]

    async def get_revision(
        self, db: AsyncSession, principal: Principal, workflow_id: str, revision_id: str,
    ) -> WorkflowRevisionDTO:
        row = await self.load_visible(db, principal, workflow_id)
        revision = await db.get(WorkflowRevision, revision_id)
        if revision is None or revision.workflow_id != row.id:
            raise PlatformError('COMMON_404', '工作流版本不存在', 404)
        return self.revision_dto(revision)

    async def current_revision(
        self, db: AsyncSession, row: Workflow,
    ) -> WorkflowRevision:
        if not row.current_revision_id:
            raise PlatformError('WORKFLOW_EMPTY', '工作流没有版本', 400)
        revision = await db.get(WorkflowRevision, row.current_revision_id)
        if revision is None:
            raise PlatformError('WORKFLOW_EMPTY', '工作流没有版本', 400)
        return revision

    async def validate(
        self, db: AsyncSession, principal: Principal, workflow_id: str,
        body: WorkflowValidateInput,
    ) -> WorkflowValidationDTO:
        row = await self.load_visible(db, principal, workflow_id)
        if body.definition is not None:
            definition = body.definition
        elif body.revision_id:
            revision = await db.get(WorkflowRevision, body.revision_id)
            if revision is None or revision.workflow_id != row.id:
                raise PlatformError('COMMON_404', '工作流版本不存在', 404)
            definition = _parse(revision.definition_json)
        else:
            definition = _parse((await self.current_revision(db, row)).definition_json)
        errors = await self.check_definition(db, principal, definition)
        return WorkflowValidationDTO(valid=not errors, errors=errors)

    async def publish(
        self, db: AsyncSession, principal: Principal, workflow_id: str, revision_id: str,
    ) -> Workflow:
        row = await self.load_owned(db, principal, workflow_id)
        revision = await db.get(WorkflowRevision, revision_id)
        if revision is None or revision.workflow_id != row.id:
            raise PlatformError('COMMON_404', '工作流版本不存在', 404)
        errors = await self.check_definition(db, principal, _parse(revision.definition_json))
        if errors:
            first = errors[0]
            raise PlatformError(
                'WORKFLOW_INVALID',
                f'{first["path"]}: {first["message"]}',
                400,
            )
        row.status = 'PUBLISHED'
        row.current_revision_id = revision.id
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def _append_revision(
        self, db: AsyncSession, principal: Principal, row: Workflow, definition: dict,
    ) -> WorkflowRevision:
        last = await db.scalar(select(func.max(WorkflowRevision.revision_no)).where(
            WorkflowRevision.workflow_id == row.id,
        ))
        revision = WorkflowRevision(
            organization_id=row.organization_id,
            id=uuid4().hex, workflow_id=row.id, revision_no=(last or 0) + 1,
            schema_version=1,
            definition_json=json.dumps(definition, ensure_ascii=False),
            creator=principal.subject_id, create_time=now_ms(),
        )
        db.add(revision)
        await db.flush()
        row.current_revision_id = revision.id
        await db.flush()
        return revision

    async def _validated_definition(
        self, db: AsyncSession, principal: Principal, definition: Any,
    ) -> None:
        errors = await self.check_definition(db, principal, definition)
        if errors:
            first = errors[0]
            raise PlatformError(
                'WORKFLOW_INVALID', f'{first["path"]}: {first["message"]}', 400,
            )

    async def check_definition(
        self, db: AsyncSession, principal: Principal, definition: Any,
    ) -> list[dict[str, str]]:
        """Structural issues plus reference authorization at their JSON paths."""
        errors = validate_definition(definition, self.limits)
        if not isinstance(definition, dict):
            return errors
        nodes = definition.get('nodes')
        if not isinstance(nodes, list):
            return errors
        for index, node in enumerate(nodes):
            if not isinstance(node, dict):
                continue
            config = node.get('config')
            if not isinstance(config, dict):
                continue
            base = f'$.nodes[{index}].config'
            if node.get('type') == 'retrieve':
                for knowledge_id in config.get('knowledgeIds') or []:
                    if not isinstance(knowledge_id, str):
                        continue
                    try:
                        await authorize(
                            db, principal, 'use',
                            ResourceRef('knowledge', knowledge_id),
                        )
                    except PlatformError as exc:
                        if exc.http_status == 403:
                            errors.append({
                                'path': f'{base}.knowledgeIds',
                                'code': 'WORKFLOW_KNOWLEDGE_DENIED',
                                'message': f'无权使用知识库 {knowledge_id}',
                            })
                        else:
                            raise
            if node.get('type') == 'subAgent':
                revision_id = config.get('agentRevisionId')
                if not isinstance(revision_id, str) or not revision_id:
                    continue
                revision = await db.get(AgentRevision, revision_id)
                if revision is None:
                    errors.append({
                        'path': f'{base}.agentRevisionId',
                        'code': 'WORKFLOW_AGENT_MISSING',
                        'message': f'智能体版本 {revision_id} 不存在',
                    })
                    continue
                agent = await db.get(Agent, revision.agent_id)
                if (
                    agent is None
                    or agent.organization_id != principal.organization_id
                ):
                    errors.append({
                        'path': f'{base}.agentRevisionId',
                        'code': 'WORKFLOW_AGENT_MISSING',
                        'message': f'智能体版本 {revision_id} 不存在',
                    })
                    continue
                if (
                    principal.kind == 'USER'
                    and agent.owner_id != principal.user_id
                    and agent.visibility != 'ORG'
                ):
                    errors.append({
                        'path': f'{base}.agentRevisionId',
                        'code': 'WORKFLOW_AGENT_DENIED',
                        'message': f'无权使用智能体 {agent.id}',
                    })
        return errors

    # ------------------------------------------------------------------ templates

    async def template_dto(
        self, db: AsyncSession, row: WorkflowTemplate,
    ) -> WorkflowTemplateDTO:
        revision = None
        if row.current_revision_id:
            revision = await db.get(WorkflowTemplateRevision, row.current_revision_id)
        return WorkflowTemplateDTO(
            id=row.id, name=row.name, category=row.category, status=row.status,
            visibility=row.visibility, current_revision_id=row.current_revision_id,
            revision_no=revision.revision_no if revision else None,
            definition=_parse(revision.definition_json) if revision else None,
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    def template_revision_dto(
        self, revision: WorkflowTemplateRevision,
    ) -> WorkflowTemplateRevisionDTO:
        return WorkflowTemplateRevisionDTO(
            id=revision.id, template_id=revision.template_id,
            revision_no=revision.revision_no, schema_version=revision.schema_version,
            definition=_parse(revision.definition_json), creator=revision.creator,
            create_time=revision.create_time,
        )

    async def _template_scoped(
        self, db: AsyncSession, principal: Principal, template_id: str,
    ):
        return await db.scalar(select(WorkflowTemplate).where(
            WorkflowTemplate.id == template_id,
            WorkflowTemplate.organization_id == principal.organization_id,
        ))

    async def load_template_visible(
        self, db, principal, template_id,
    ) -> WorkflowTemplate:
        _user(principal)
        row = await self._template_scoped(db, principal, template_id)
        if row is None:
            raise PlatformError('COMMON_404', '工作流模板不存在', 404)
        allowed = await db.scalar(select(WorkflowTemplate.id).where(
            WorkflowTemplate.id == template_id,
            await visible_predicate(
                db, WorkflowTemplate, principal, 'read', kind='workflow_template',
            ),
        ))
        if allowed is None:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def load_template_owned(
        self, db, principal, template_id,
    ) -> WorkflowTemplate:
        user_id = _user(principal)
        row = await self._template_scoped(db, principal, template_id)
        if row is None:
            raise PlatformError('COMMON_404', '工作流模板不存在', 404)
        if row.owner_id != user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def list_templates(
        self, db: AsyncSession, principal: Principal,
    ) -> list[WorkflowTemplate]:
        _user(principal)
        rows = await db.scalars(select(WorkflowTemplate).where(
            await visible_predicate(
                db, WorkflowTemplate, principal, 'read', kind='workflow_template',
            ),
        ).order_by(WorkflowTemplate.create_time.desc(), WorkflowTemplate.id))
        return list(rows)

    def _template_meta(self, values: dict) -> dict:
        if 'visibility' in values and values['visibility'] is not None:
            visibility = str(values['visibility']).strip().upper()
            if visibility not in WORKFLOW_VISIBILITIES:
                _bad(f'未知可见范围 {visibility}')
            values['visibility'] = visibility
        if 'status' in values and values['status'] is not None:
            status = str(values['status']).strip().upper()
            if status not in TEMPLATE_STATUSES:
                _bad(f'未知状态 {status}')
            values['status'] = status
        return values

    async def create_template(
        self, db: AsyncSession, principal: Principal, body: WorkflowTemplateInput,
    ) -> WorkflowTemplate:
        owner_id = _user(principal)
        values = self._template_meta(body.model_dump(exclude_unset=True, by_alias=False))
        name = str(values.get('name') or '').strip()
        if not name:
            _bad('name 不能为空')
        definition = body.definition if body.definition is not None else default_definition()
        await self._validated_definition(db, principal, definition)
        row = WorkflowTemplate(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await _primary_department(db, owner_id), name=name,
            category=values.get('category'),
            visibility=values.get('visibility', 'PRIVATE'),
            status=values.get('status', 'DRAFT'),
            creator=principal.subject_id, updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        await self._append_template_revision(db, principal, row, definition)
        return row

    async def update_template(
        self, db: AsyncSession, principal: Principal, template_id: str,
        body: WorkflowTemplateInput,
    ) -> WorkflowTemplate:
        row = await self.load_template_owned(db, principal, template_id)
        values = self._template_meta(body.model_dump(exclude_unset=True, by_alias=False))
        if 'name' in values:
            name = str(values['name'] or '').strip()
            if not name:
                _bad('name 不能为空')
            row.name = name
        if 'category' in values:
            row.category = values['category']
        if 'visibility' in values:
            row.visibility = values['visibility']
        if 'status' in values:
            row.status = values['status']
        if body.definition is not None:
            await self._validated_definition(db, principal, body.definition)
            await self._append_template_revision(db, principal, row, body.definition)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete_template(
        self, db: AsyncSession, principal: Principal, template_id: str,
    ) -> bool:
        row = await self.load_template_owned(db, principal, template_id)
        await db.execute(delete(WorkflowTemplateRevision).where(
            WorkflowTemplateRevision.template_id == row.id,
        ))
        await db.delete(row)
        await db.flush()
        return True

    async def template_revisions(
        self, db: AsyncSession, principal: Principal, template_id: str,
    ) -> list[WorkflowTemplateRevisionDTO]:
        row = await self.load_template_visible(db, principal, template_id)
        rows = await db.scalars(select(WorkflowTemplateRevision).where(
            WorkflowTemplateRevision.template_id == row.id,
        ).order_by(WorkflowTemplateRevision.revision_no.desc()))
        return [self.template_revision_dto(revision) for revision in rows]

    async def _append_template_revision(
        self, db: AsyncSession, principal: Principal, row: WorkflowTemplate,
        definition: dict,
    ) -> WorkflowTemplateRevision:
        last = await db.scalar(select(func.max(
            WorkflowTemplateRevision.revision_no,
        )).where(WorkflowTemplateRevision.template_id == row.id))
        revision = WorkflowTemplateRevision(
            organization_id=row.organization_id,
            id=uuid4().hex, template_id=row.id, revision_no=(last or 0) + 1,
            schema_version=1,
            definition_json=json.dumps(definition, ensure_ascii=False),
            creator=principal.subject_id, create_time=now_ms(),
        )
        db.add(revision)
        await db.flush()
        row.current_revision_id = revision.id
        await db.flush()
        return revision

    async def instantiate_from_template(
        self, db: AsyncSession, principal: Principal, template_id: str,
        body: WorkflowFromTemplateInput,
    ) -> Workflow:
        template = await self.load_template_visible(db, principal, template_id)
        if body.template_revision_id:
            revision = await db.get(WorkflowTemplateRevision, body.template_revision_id)
            if revision is None or revision.template_id != template.id:
                raise PlatformError('COMMON_404', '工作流模板版本不存在', 404)
        else:
            if not template.current_revision_id:
                raise PlatformError('WORKFLOW_TEMPLATE_EMPTY', '工作流模板没有版本', 400)
            revision = await db.get(
                WorkflowTemplateRevision, template.current_revision_id,
            )
            if revision is None:
                raise PlatformError('WORKFLOW_TEMPLATE_EMPTY', '工作流模板没有版本', 400)
        definition = _parse(revision.definition_json)
        await self._validated_definition(db, principal, definition)
        _validate_variable_values(definition, body.variables or {})
        return await self.create(db, principal, WorkflowInput(
            name=body.name or template.name,
            definition=definition,
            visibility='PRIVATE',
        ))


# Public aliases: execution needs the same parsing and variable checks as CRUD without
# importing private helpers across modules.
parse_definition = _parse


def _validate_variable_values(definition: dict, values: dict[str, Any]) -> None:
    declared = {
        item.get('name'): item
        for item in definition_variables(definition)
        if isinstance(item, dict) and isinstance(item.get('name'), str)
    }
    extra = set(values) - set(declared)
    if extra:
        _bad(f'未知输入变量: {", ".join(sorted(extra))}')
    for name, item in declared.items():
        kind = str(item.get('type') or '')
        if name in values:
            if not _value_matches(values[name], kind):
                _bad(f'变量 {name} 不符合类型 {kind}')
        elif item.get('required') and item.get('default') is None:
            _bad(f'缺少必填变量: {name}')


validate_variable_values = _validate_variable_values
