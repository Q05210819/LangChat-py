"""Department tree, membership projection and data-scope configuration endpoints.

``users.dept_id`` stays the compatibility projection of the member's primary department and
is updated in the same transaction as membership changes. Data scope grants are stored per
RESOURCE kind for a USER or ROLE subject; the resolver compiles them to SQL predicates in
``app.auth.data_scope``. Business permission maps are configuration only: when no external
provider is selected the local RBAC decision stands and the map is never consulted.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformDTO, PlatformError, ok
from app.auth import service
from app.auth.data_scope import SCOPE_TYPES
from app.auth.entities import (
    BusinessPermissionMap,
    DataScopeGrant,
    Department,
    Role,
    User,
    UserDepartment,
)
from app.auth.policy import require_permission, resource_model
from app.auth.router import DB, Current

router = APIRouter(prefix='/api/v1/departments', tags=['departments'])
ext_router = APIRouter(prefix='/api/v1/auth', tags=['identity'])

RESOURCE_KINDS = frozenset({
    'agent', 'knowledge', 'file', 'prompt', 'datasource', 'conversation', 'mcp', 'skill',
})
ACTIONS = frozenset({'read', 'use', 'update', 'delete', 'share'})
SUBJECT_TYPES = frozenset({'USER', 'ROLE'})


async def primary_department(db: AsyncSession, user_id: str | None) -> str | None:
    """The member's primary department projection; ``None`` for anonymous or unset."""
    if not user_id:
        return None
    return await db.scalar(select(UserDepartment.department_id).where(
        UserDepartment.user_id == user_id,
        UserDepartment.is_primary.is_(True),
    ))


class DepartmentDTO(PlatformDTO):
    id: str
    name: str
    code: str | None = None
    parent_id: str | None = None
    status: int = 1
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int

    model_config = {'from_attributes': True}


class DepartmentInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    code: str | None = Field(default=None, max_length=100)
    parent_id: str | None = Field(default=None, max_length=50)
    status: int | None = None


class DepartmentNode(PlatformDTO):
    id: str
    name: str
    code: str | None = None
    parent_id: str | None = None
    status: int = 1
    children: list['DepartmentNode'] = []


DepartmentNode.model_rebuild()


class UserDepartmentsDTO(PlatformDTO):
    user_id: str
    department_ids: list[str]
    primary_id: str | None = None


class UserDepartmentsInput(PlatformDTO):
    department_ids: list[str] = []
    primary_id: str | None = None


class DataScopeInput(PlatformDTO):
    resource_kind: str
    scope_type: str
    custom_scope: dict[str, Any] | None = None


class DataScopeDTO(PlatformDTO):
    resource_kind: str
    scope_type: str
    custom_scope: dict[str, Any] | None = None


class BusinessPermissionMapInput(PlatformDTO):
    provider_key: str = Field(min_length=1, max_length=50)
    local_permission: str = Field(min_length=1, max_length=100)
    resource_kind: str
    action: str
    external_code: str = Field(min_length=1, max_length=100)
    enabled: bool = True


class BusinessPermissionMapDTO(PlatformDTO):
    id: str
    provider_key: str
    local_permission: str
    resource_kind: str
    action: str
    external_code: str
    enabled: bool


def _bad(message: str):
    raise PlatformError('COMMON_400', message)


def _self_path(department_id: str, parent: Department | None) -> str:
    prefix = (parent.ancestor_path or '/') if parent else '/'
    if not prefix.endswith('/'):
        prefix += '/'
    return f'{prefix}{department_id}/'


async def _scoped(db: AsyncSession, current: service.Identity, model, entity_id: str):
    entity = await db.scalar(select(model).where(
        model.id == entity_id, model.organization_id == current.principal.organization_id,
    ))
    if entity is None:
        raise PlatformError('COMMON_404', '记录不存在', 404)
    return entity


async def _parent(db: AsyncSession, current: service.Identity, parent_id: str | None):
    if not parent_id:
        return None
    return await _scoped(db, current, Department, parent_id)


async def _descendant_ids(db: AsyncSession, current: service.Identity, department_id: str) -> set[str]:
    rows = await db.scalars(select(Department).where(
        Department.organization_id == current.principal.organization_id,
    ))
    return {row.id for row in rows if f'/{department_id}/' in (row.ancestor_path or '')}


def _dto(row: Department) -> DepartmentDTO:
    return DepartmentDTO(
        id=row.id, name=row.name, code=row.code, parent_id=row.parent_id,
        status=row.status, creator=row.creator, updater=row.updater,
        create_time=row.create_time, update_time=row.update_time,
    )


@router.get('')
async def list_departments(db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    rows = await db.scalars(select(Department).where(
        Department.organization_id == current.principal.organization_id,
    ).order_by(Department.create_time, Department.id))
    return ok([_dto(row) for row in rows])


@router.get('/tree')
async def department_tree(db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    rows = list(await db.scalars(select(Department).where(
        Department.organization_id == current.principal.organization_id,
    ).order_by(Department.create_time, Department.id)))
    nodes = {row.id: DepartmentNode(
        id=row.id, name=row.name, code=row.code, parent_id=row.parent_id,
        status=row.status, children=[],
    ) for row in rows}
    roots: list[DepartmentNode] = []
    for row in rows:
        node = nodes[row.id]
        if row.parent_id and row.parent_id in nodes:
            nodes[row.parent_id].children.append(node)
        else:
            roots.append(node)
    return ok(roots)


@router.get('/{department_id}')
async def get_department(department_id: str, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    return ok(_dto(await _scoped(db, current, Department, department_id)))


@router.post('')
async def create_department(body: DepartmentInput, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    if not body.name or not body.name.strip():
        _bad('name 不能为空')
    parent = await _parent(db, current, body.parent_id)
    row = Department(
        organization_id=current.principal.organization_id,
        name=body.name.strip(), code=body.code or None,
        parent_id=body.parent_id or None,
        status=body.status if body.status is not None else 1,
        creator=current.principal.subject_id, updater=current.principal.subject_id,
    )
    db.add(row)
    await db.flush()
    row.ancestor_path = _self_path(row.id, parent)
    await db.flush()
    return ok(_dto(row))


@router.put('/{department_id}')
async def update_department(
    department_id: str, body: DepartmentInput, db: DB, current: Current,
):
    require_permission(current.principal, 'langnexa:user:list')
    row = await _scoped(db, current, Department, department_id)
    values = body.model_dump(exclude_unset=True, by_alias=False)
    if 'name' in values:
        if not values['name'] or not values['name'].strip():
            _bad('name 不能为空')
        row.name = values['name'].strip()
    if 'code' in values:
        row.code = values['code'] or None
    if 'status' in values and values['status'] is not None:
        row.status = values['status']
    if 'parent_id' in values and values['parent_id'] != row.parent_id:
        new_parent_id = values['parent_id'] or None
        if new_parent_id == row.id:
            _bad('部门不能以自身为父级')
        descendants = await _descendant_ids(db, current, row.id)
        if new_parent_id in descendants:
            _bad('部门不能形成循环')
        parent = await _parent(db, current, new_parent_id)
        old_path = row.ancestor_path or ''
        row.parent_id = new_parent_id
        row.ancestor_path = _self_path(row.id, parent)
        # Rebase every descendant path under the new prefix.
        if old_path and row.ancestor_path != old_path:
            children = await db.scalars(select(Department).where(
                Department.organization_id == current.principal.organization_id,
                Department.id != row.id,
            ))
            for child in children:
                if old_path in (child.ancestor_path or ''):
                    child.ancestor_path = (child.ancestor_path or '').replace(
                        old_path, row.ancestor_path, 1,
                    )
    row.updater = current.principal.subject_id
    await db.flush()
    return ok(_dto(row))


@router.delete('/{department_id}')
async def delete_department(department_id: str, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    row = await _scoped(db, current, Department, department_id)
    if await db.scalar(select(Department.id).where(Department.parent_id == row.id).limit(1)):
        _bad('请先删除子部门')
    await db.execute(delete(UserDepartment).where(UserDepartment.department_id == row.id))
    await db.delete(row)
    await db.flush()
    return ok(True)


async def _sync_primary_projection(db: AsyncSession, user: User) -> None:
    primary = await db.scalar(select(UserDepartment.department_id).where(
        UserDepartment.user_id == user.id, UserDepartment.is_primary.is_(True),
    ))
    user.dept_id = primary
    await db.flush()


@ext_router.get('/users/{user_id}/departments')
async def get_user_departments(user_id: str, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    await _scoped(db, current, User, user_id)
    rows = list(await db.scalars(select(UserDepartment).where(
        UserDepartment.user_id == user_id,
    )))
    return ok(UserDepartmentsDTO(
        user_id=user_id,
        department_ids=[row.department_id for row in rows],
        primary_id=next((row.department_id for row in rows if row.is_primary), None),
    ))


@ext_router.put('/users/{user_id}/departments')
async def set_user_departments(user_id: str, body: UserDepartmentsInput, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    user = await _scoped(db, current, User, user_id)
    department_ids = list(dict.fromkeys(body.department_ids))
    for department_id in department_ids:
        await _scoped(db, current, Department, department_id)
    primary_id = body.primary_id
    if primary_id and primary_id not in department_ids:
        _bad('主部门必须在部门列表中')
    if not primary_id and department_ids:
        _bad('多个部门时必须指定一个主部门')
    await db.execute(delete(UserDepartment).where(UserDepartment.user_id == user_id))
    for department_id in department_ids:
        db.add(UserDepartment(
            organization_id=current.principal.organization_id,
            user_id=user_id, department_id=department_id,
            is_primary=department_id == primary_id,
        ))
    await db.flush()
    await _sync_primary_projection(db, user)
    return ok(True)


@ext_router.get('/roles/{role_id}/data-scopes')
async def get_role_data_scopes(role_id: str, db: DB, current: Current):
    require_permission(current.principal, 'langnexa:role:list')
    await _scoped(db, current, Role, role_id)
    rows = list(await db.scalars(select(DataScopeGrant).where(
        DataScopeGrant.organization_id == current.principal.organization_id,
        DataScopeGrant.subject_type == 'ROLE',
        DataScopeGrant.subject_id == role_id,
    ).order_by(DataScopeGrant.resource_kind, DataScopeGrant.id)))
    return ok([DataScopeDTO(
        resource_kind=row.resource_kind, scope_type=row.scope_type,
        custom_scope=_json(row.custom_scope_json),
    ) for row in rows])


def _json(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def _reject_foreign_ids(
    db: AsyncSession, organization_id: str, model, values: list, label: str,
) -> None:
    """Reject custom-scope ids that belong to a different organization.

    Persisting a foreign id would otherwise look like a valid grant; the scope
    predicate also constrains by organization at query time, but configuration
    must not accept another tenant's ids in the first place.
    """
    wanted = {str(value) for value in values if value}
    if not wanted:
        return
    foreign = set(await db.scalars(select(model.id).where(
        model.id.in_(wanted),
        model.organization_id != organization_id,
    )))
    if foreign:
        _bad(f'数据范围包含其他组织的{label}: {sorted(foreign)}')


@ext_router.put('/roles/{role_id}/data-scopes')
async def set_role_data_scopes(role_id: str, body: list[DataScopeInput], db: DB, current: Current):
    require_permission(current.principal, 'langnexa:role:list')
    role = await _scoped(db, current, Role, role_id)
    if role.id == 'role_admin':
        _bad('内置管理员的全部权限不可编辑')
    seen: set[str] = set()

    organization_id = current.principal.organization_id
    for item in body:
        if item.resource_kind not in RESOURCE_KINDS:
            _bad(f'未知资源类型 {item.resource_kind}')
        if item.scope_type not in SCOPE_TYPES:
            _bad(f'未知数据范围 {item.scope_type}')
        if item.resource_kind in seen:
            _bad('同一资源类型只能配置一个数据范围')
        seen.add(item.resource_kind)
        if item.scope_type == 'CUSTOM' and not item.custom_scope:
            _bad('CUSTOM 必须提供 customScope')
        if item.scope_type == 'CUSTOM':
            departments = item.custom_scope.get('departmentIds')
            if isinstance(departments, list) and departments:
                await _reject_foreign_ids(db, organization_id, Department, departments, '部门')
            ids = item.custom_scope.get('ids')
            model = resource_model(item.resource_kind)
            if model is not None and isinstance(ids, list) and ids:
                await _reject_foreign_ids(db, organization_id, model, ids, '资源')
    await db.execute(delete(DataScopeGrant).where(
        DataScopeGrant.organization_id == current.principal.organization_id,
        DataScopeGrant.subject_type == 'ROLE',
        DataScopeGrant.subject_id == role_id,
    ))
    for item in body:
        db.add(DataScopeGrant(
            organization_id=current.principal.organization_id,
            subject_type='ROLE', subject_id=role_id,
            resource_kind=item.resource_kind, scope_type=item.scope_type,
            custom_scope_json=json.dumps(item.custom_scope, ensure_ascii=False)
            if item.custom_scope else None,
            creator=current.principal.subject_id, updater=current.principal.subject_id,
        ))
    await db.flush()
    return ok(True)


@ext_router.get('/business-permission-maps')
async def get_business_permission_maps(db: DB, current: Current):
    require_permission(current.principal, 'langnexa:role:list')
    rows = list(await db.scalars(select(BusinessPermissionMap).where(
        BusinessPermissionMap.organization_id == current.principal.organization_id,
    ).order_by(BusinessPermissionMap.provider_key, BusinessPermissionMap.create_time)))
    return ok([BusinessPermissionMapDTO(
        id=row.id, provider_key=row.provider_key, local_permission=row.local_permission,
        resource_kind=row.resource_kind, action=row.action, external_code=row.external_code,
        enabled=bool(row.enabled),
    ) for row in rows])


@ext_router.put('/business-permission-maps')
async def set_business_permission_maps(
    body: list[BusinessPermissionMapInput], db: DB, current: Current,
):
    require_permission(current.principal, 'langnexa:role:list')
    seen: set[tuple[str, str, str]] = set()
    for item in body:
        if item.resource_kind not in RESOURCE_KINDS:
            _bad(f'未知资源类型 {item.resource_kind}')
        if item.action not in ACTIONS:
            _bad(f'未知动作 {item.action}')
        key = (item.provider_key, item.resource_kind, item.action)
        if key in seen:
            _bad('同一 provider/resource/action 只能配置一次')
        seen.add(key)
    await db.execute(delete(BusinessPermissionMap).where(
        BusinessPermissionMap.organization_id == current.principal.organization_id,
    ))
    for item in body:
        db.add(BusinessPermissionMap(
            organization_id=current.principal.organization_id,
            provider_key=item.provider_key, local_permission=item.local_permission,
            resource_kind=item.resource_kind, action=item.action,
            external_code=item.external_code, enabled=item.enabled,
            creator=current.principal.subject_id,
        ))
    await db.flush()
    return ok(True)
