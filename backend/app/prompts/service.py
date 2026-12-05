"""Prompt template CRUD with append-only revisions and safe single-pass interpolation.

Editable fields live on the template; content and variables live on immutable revisions so a
published Agent keeps the exact prompt it froze. Interpolation accepts only ``{{variableName}}``
for declared, typed variables; there is no expression, loop, include, filter or recursion.
"""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import Principal
from app.prompts.entities import PromptTemplate, PromptTemplateRevision
from app.prompts.schemas import (
    PromptInput,
    PromptRevisionDTO,
    PromptTemplateDTO,
    PromptVariable,
)

VAR_NAME_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{0,63}$')
VAR_TOKEN_RE = re.compile(r'\{\{([A-Za-z][A-Za-z0-9_]{0,63})\}\}')
TYPE_NAMES = frozenset({'STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'ENUM'})
VISIBILITIES = frozenset({'PRIVATE', 'ORG'})
STATUSES = frozenset({'DRAFT', 'ENABLED', 'PUBLISHED', 'DISABLED'})


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _bad(message: str):
    raise PlatformError('COMMON_400', message)


def _matches_type(value: Any, var_type: str, enum: list[str] | None) -> bool:
    if var_type == 'STRING':
        return isinstance(value, str)
    if var_type == 'INTEGER':
        return isinstance(value, int) and not isinstance(value, bool)
    if var_type == 'NUMBER':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if var_type == 'BOOLEAN':
        return isinstance(value, bool)
    if var_type == 'ENUM':
        return isinstance(value, str) and enum is not None and value in enum
    return False


def validate_variables(variables: list[PromptVariable]) -> list[dict]:
    result: list[dict] = []
    seen: set[str] = set()
    for variable in variables:
        if not VAR_NAME_RE.match(variable.name):
            _bad(f'变量名不合法: {variable.name}')
        if variable.name in seen:
            _bad(f'变量重复: {variable.name}')
        seen.add(variable.name)
        var_type = (variable.type or '').upper()
        if var_type not in TYPE_NAMES:
            _bad(f'未知变量类型: {variable.type}')
        enum = variable.enum
        if var_type == 'ENUM' and (not enum or not all(isinstance(item, str) for item in enum)):
            _bad(f'ENUM 变量 {variable.name} 必须提供非空 enum')
        if variable.required:
            if variable.default is not None:
                _bad(f'必填变量 {variable.name} 不可设置默认值')
            if var_type == 'ENUM' and enum and variable.default is not None:
                _bad(f'ENUM 变量 {variable.name} 默认值不合法')
        elif variable.default is not None:
            if not _matches_type(variable.default, var_type, enum):
                _bad(f'变量 {variable.name} 默认值不符合类型 {var_type}')
        result.append({
            'name': variable.name, 'type': var_type, 'required': bool(variable.required),
            'default': variable.default, 'enum': enum,
        })
    return result


def validate_content(content: str, variables: list[dict]) -> None:
    declared = {item['name'] for item in variables}
    stripped = VAR_TOKEN_RE.sub('', content or '')
    if any(token in stripped for token in ('{{', '}}', '{%', '%}')):
        _bad('插值语法只支持 {{variableName}}')
    for name in VAR_TOKEN_RE.findall(content or ''):
        if name not in declared:
            _bad(f'插值引用了未声明变量: {name}')


def render(content: str, variables: list[dict], values: dict[str, Any] | None) -> str:
    values = dict(values or {})
    declared = {item['name'] for item in variables}
    extra = set(values) - declared
    if extra:
        _bad(f'未知输入变量: {", ".join(sorted(extra))}')

    def _format(value: Any, var_type: str) -> str:
        if var_type == 'BOOLEAN':
            return 'true' if value else 'false'
        return str(value)

    rendered = content or ''
    for variable in variables:
        name = variable['name']
        var_type = variable['type']
        if name in values:
            value = values[name]
            if not _matches_type(value, var_type, variable.get('enum')):
                _bad(f'变量 {name} 不符合类型 {var_type}')
        elif variable['required']:
            _bad(f'缺少必填变量: {name}')
        elif variable.get('default') is not None:
            value = variable['default']
        else:
            value = ''
        rendered = rendered.replace(f'{{{{{name}}}}}', _format(value, var_type))
    return rendered


async def _primary_department(db: AsyncSession, user_id: str) -> str | None:
    return await db.scalar(select(UserDepartment.department_id).where(
        UserDepartment.user_id == user_id,
        UserDepartment.is_primary.is_(True),
    ))


def _variables(raw: str | None) -> list[dict]:
    try:
        parsed = json.loads(raw or '[]')
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


class PromptService:
    async def dto(self, db: AsyncSession, row: PromptTemplate) -> PromptTemplateDTO:
        revision = None
        if row.current_revision_id:
            revision = await db.get(PromptTemplateRevision, row.current_revision_id)
        return PromptTemplateDTO(
            id=row.id, name=row.name, category=row.category, visibility=row.visibility,
            status=row.status, current_revision_id=row.current_revision_id,
            content=revision.content if revision else '',
            variables=_variables(revision.variables_json if revision else None),
            creator=row.creator, updater=row.updater,
            create_time=row.create_time, update_time=row.update_time,
        )

    def revision_dto(self, revision: PromptTemplateRevision) -> PromptRevisionDTO:
        return PromptRevisionDTO(
            id=revision.id, template_id=revision.template_id,
            revision_no=revision.revision_no, schema_version=revision.schema_version,
            content=revision.content, variables=_variables(revision.variables_json),
            creator=revision.creator, create_time=revision.create_time,
        )

    async def _scoped(self, db: AsyncSession, principal: Principal, prompt_id: str):
        return await db.scalar(select(PromptTemplate).where(
            PromptTemplate.id == prompt_id,
            PromptTemplate.organization_id == principal.organization_id,
        ))

    async def load_visible(self, db, principal, prompt_id) -> PromptTemplate:
        _user(principal)
        row = await self._scoped(db, principal, prompt_id)
        if row is None:
            raise PlatformError('COMMON_404', '提示词模板不存在', 404)
        allowed = await db.scalar(select(PromptTemplate.id).where(
            PromptTemplate.id == prompt_id,
            await visible_predicate(db, PromptTemplate, principal, 'read', kind='prompt'),
        ))
        if allowed is None:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def load_owned(self, db, principal, prompt_id) -> PromptTemplate:
        user_id = _user(principal)
        row = await self._scoped(db, principal, prompt_id)
        if row is None:
            raise PlatformError('COMMON_404', '提示词模板不存在', 404)
        if row.owner_id != user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def list(self, db: AsyncSession, principal: Principal) -> list[PromptTemplate]:
        _user(principal)
        rows = await db.scalars(select(PromptTemplate).where(
            await visible_predicate(db, PromptTemplate, principal, 'read', kind='prompt'),
        ).order_by(PromptTemplate.create_time.desc(), PromptTemplate.id))
        return list(rows)

    async def _append_revision(
        self, db: AsyncSession, principal: Principal, row: PromptTemplate,
        content: str, variables: list[dict],
    ) -> PromptTemplateRevision:
        last = await db.scalar(select(func.max(PromptTemplateRevision.revision_no)).where(
            PromptTemplateRevision.template_id == row.id,
        ))
        revision = PromptTemplateRevision(
            organization_id=row.organization_id,
            id=uuid4().hex, template_id=row.id, revision_no=(last or 0) + 1,
            schema_version=1, content=content,
            variables_json=json.dumps(variables, ensure_ascii=False),
            creator=principal.subject_id, create_time=now_ms(),
        )
        db.add(revision)
        await db.flush()
        row.current_revision_id = revision.id
        await db.flush()
        return revision

    def _validated_meta(self, values: dict, creating: bool) -> dict:
        if 'visibility' in values:
            visibility = str(values['visibility'] or '').strip().upper()
            if visibility not in VISIBILITIES:
                _bad(f'未知可见范围 {visibility}')
            values['visibility'] = visibility
        if 'status' in values:
            status = str(values['status'] or '').strip().upper()
            if status not in STATUSES:
                _bad(f'未知状态 {status}')
            values['status'] = status
        return values

    async def create(self, db: AsyncSession, principal: Principal, body: PromptInput) -> PromptTemplate:
        owner_id = _user(principal)
        values = self._validated_meta(body.model_dump(exclude_unset=True, by_alias=False), True)
        name = values.get('name') or (body.name or '')
        if not name or not str(name).strip():
            _bad('name 不能为空')
        variables = validate_variables(body.variables or [])
        content = body.content or ''
        validate_content(content, variables)
        row = PromptTemplate(
            organization_id=principal.organization_id, owner_id=owner_id,
            department_id=await _primary_department(db, owner_id),
            name=str(name).strip(), category=values.get('category'),
            visibility=values.get('visibility', 'PRIVATE'),
            status=values.get('status', 'DRAFT'),
            creator=principal.subject_id, updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        await self._append_revision(db, principal, row, content, variables)
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, prompt_id: str, body: PromptInput,
    ) -> PromptTemplate:
        row = await self.load_owned(db, principal, prompt_id)
        values = self._validated_meta(body.model_dump(exclude_unset=True, by_alias=False), False)
        if 'name' in values:
            if not values['name'] or not str(values['name']).strip():
                _bad('name 不能为空')
            row.name = str(values['name']).strip()
        if 'category' in values:
            row.category = values['category']
        if 'visibility' in values:
            row.visibility = values['visibility']
        if 'status' in values:
            row.status = values['status']

        if 'content' in values or 'variables' in values:
            current = None
            if row.current_revision_id:
                current = await db.get(PromptTemplateRevision, row.current_revision_id)
            variables = validate_variables(
                body.variables if 'variables' in values and body.variables is not None
                else [_variable_from(item) for item in _variables(
                    current.variables_json if current else None,
                )]
            )
            content = values.get('content', current.content if current else '')
            validate_content(content, variables)
            await self._append_revision(db, principal, row, content, variables)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete(self, db: AsyncSession, principal: Principal, prompt_id: str) -> bool:
        row = await self.load_owned(db, principal, prompt_id)
        await db.execute(delete(PromptTemplateRevision).where(
            PromptTemplateRevision.template_id == row.id,
        ))
        await db.delete(row)
        await db.flush()
        return True

    async def revisions(self, db: AsyncSession, principal: Principal, prompt_id: str):
        row = await self.load_visible(db, principal, prompt_id)
        rows = await db.scalars(select(PromptTemplateRevision).where(
            PromptTemplateRevision.template_id == row.id,
        ).order_by(PromptTemplateRevision.revision_no.desc()))
        return [self.revision_dto(revision) for revision in rows]

    async def current_revision(
        self, db: AsyncSession, row: PromptTemplate,
    ) -> PromptTemplateRevision:
        if not row.current_revision_id:
            raise PlatformError('PROMPT_TEMPLATE_EMPTY', '提示词模板没有版本', 400)
        revision = await db.get(PromptTemplateRevision, row.current_revision_id)
        if revision is None:
            raise PlatformError('PROMPT_TEMPLATE_EMPTY', '提示词模板没有版本', 400)
        return revision


def _variable_from(item: dict) -> PromptVariable:
    return PromptVariable(
        name=item.get('name', ''), type=item.get('type', 'STRING'),
        required=bool(item.get('required', False)), default=item.get('default'),
        enum=item.get('enum'),
    )
