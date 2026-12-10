import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError, ok
from app.auth import service
from app.auth.entities import (
    Menu,
    Role,
    RoleMenu,
    Session,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.menus import access_routes, menu_tree
from app.auth.policy import require_permission
from app.auth.schemas import (
    LoginInput,
    MenuDTO,
    MenuInput,
    RoleDTO,
    RoleInput,
    RoleMenuInput,
    SwitchOrganizationInput,
    UserDTO,
    UserInput,
    UserRoleInput,
)
from app.billing import entitlements
from app.features.resolver import resolve_features
from app.tenancy import lifecycle_gate
from app.tenancy.context import set_context

router = APIRouter(prefix='/api/v1/auth', tags=['identity'])


async def transaction(request: Request):
    try:
        async with request.app.state.database.sessions.begin() as db:
            yield db
    except IntegrityError as exc:
        raise PlatformError('COMMON_400', '数据重复或关联约束不满足') from exc


DB = Annotated[AsyncSession, Depends(transaction, scope='function')]


async def plain_session(request: Request):
    # Login needs to persist the failed-attempt counter before raising, so it manages its
    # own commit/rollback on a session that is not wrapped in ``sessions.begin()``.
    async with request.app.state.database.sessions() as db:
        yield db


LoginDB = Annotated[AsyncSession, Depends(plain_session)]


async def current_identity(request: Request):
    # Authenticate in a short session of its own: the tenant context must be established
    # *before* the endpoint's request transaction begins, otherwise PostgreSQL RLS would
    # inspect an empty ``app.organization_id`` GUC for every authenticated query.
    async with request.app.state.database.sessions() as db:
        identity = await service.authenticate(
            db, request.headers.get('Authorization'), request.app.state.settings,
        )
        if identity and identity.principal:
            # Establish the tenant context *before* any tenant-scoped read below.
            # ``enforce_rate_limit`` resolves the subscription/plan, both tenant-scoped, and
            # the ORM filter fails closed with TENANCY_CONTEXT_MISSING when no context is
            # set. The ContextVar is task-local and is not reset when this session block
            # exits, so the endpoint's later work still sees it; ``TenantContextMiddleware``
            # clears it at request end.
            set_context(identity.principal.organization_id, identity.principal.account_id or '')
            # Per-organization plan RPM, enforced for every authenticated request before the
            # endpoint's own transaction starts. A plan without a rate passes through.
            await entitlements.enforce_rate_limit(
                db, request.app.state.rate_limiter, identity.principal.organization_id,
                enabled=request.app.state.settings.rate_limit_enabled,
            )
            # Lifecycle gate: a DEACTIVATED or PENDING_DELETION organization may only reach
            # the allowlisted lifecycle/session/billing endpoints. This uses the new
            # ``lifecycle_state`` column, never the billing ``status`` (SUSPENDED stays
            # read-only and must keep working on /billing/usage and /billing/subscription).
            if not lifecycle_gate.path_allowed(request.url.path):
                await lifecycle_gate.enforce_active(
                    db, identity.principal.organization_id,
                )
    return identity


Current = Annotated[service.Identity, Depends(current_identity)]


def _login_rate_key(username: str) -> str:
    # Usernames may contain arbitrary characters; a bounded, case-folded form keeps
    # the Redis key stable and short without changing the login lookup itself.
    return username.strip().lower()[:100]


@router.post('/login')
async def login(body: LoginInput, request: Request, db: LoginDB):
    settings = request.app.state.settings
    client_ip = request.client.host if request.client else 'unknown'
    # Rate limiting runs before the database is touched and before the failed-attempt
    # counter: being throttled must not look like a bad password.
    limited = await request.app.state.rate_limiter.hit(
        f'login:ip:{client_ip}:user:{_login_rate_key(body.username)}',
        settings.login_rate_limit, settings.login_rate_window_seconds,
        enabled=settings.rate_limit_enabled,
    )
    if not limited:
        raise PlatformError('AUTH_RATE_LIMITED', '登录尝试过于频繁，请稍后再试', 429)
    try:
        result = await service.login(
            db, request.app.state.settings, body.username,
            body.password.get_secret_value(), body.organization_slug,
        )
        await db.commit()
        return ok(result)
    except Exception:
        await db.rollback()
        raise


@router.get('/me')
async def me(db: DB, current: Current):
    """Return the caller's profile plus their organization's effective feature map.

    The feature map is resolved through the plan in force (Wave 3 subscriptions), so a
    plan change is reflected here on the next call without re-login.
    """
    features = await resolve_features(db, current.principal.organization_id)
    return ok({**current.profile.model_dump(), 'features': features})


@router.get('/organization-profile')
async def organization_profile(db: DB, current: Current):
    """Return the organization identity plus its effective (resolved) feature map."""
    features = await resolve_features(db, current.principal.organization_id)
    return ok({
        'organizationId': current.principal.organization_id,
        'features': features,
    })


@router.get('/organizations')
async def organizations(db: DB, current: Current):
    """List the organizations the signed-in account can switch between."""
    account_id = current.principal.account_id
    if not account_id:
        raise PlatformError('AUTH_ORG_SWITCH_DENIED', '当前凭据没有账号身份', 403)
    return ok(await service.list_organizations(
        db, account_id, current.principal.organization_id,
    ))


@router.post('/switch-organization')
async def switch_organization(body: SwitchOrganizationInput, db: DB, current: Current):
    """Switch the current session to another organization membership."""
    switched = await service.switch_organization(
        db,
        current.session.id if current.session else None,
        current.principal.account_id,
        body.organization_slug,
    )
    return ok(switched.profile)


@router.post('/logout')
async def logout(db: DB, current: Current):
    # ``Current`` authenticates in its own short session, so the loaded Session row is
    # detached; persist the revocation through the request session explicitly.
    if current.session is not None:
        await db.execute(
            update(Session).where(Session.id == current.session.id).values(revoked_at=now_ms())
        )
    return ok(True)


@router.get('/access-routes')
async def routes(current: Current):
    return ok(access_routes(current.menus))


@router.get('/menus/tree')
async def menus_tree(db: DB, current: Current, keyword: str | None = None, type: str | None = None):
    require_permission(current.principal, 'langnexa:menu:list')
    menus = list(await db.scalars(select(Menu).where(
        Menu.organization_id == current.principal.organization_id,
    )))
    return ok(menu_tree(menus, keyword=keyword, type_filter=type))


async def scoped(db: AsyncSession, current: service.Identity, model, entity_id: str):
    entity = await db.scalar(select(model).where(
        model.id == entity_id, model.organization_id == current.principal.organization_id,
    ))
    if entity is None:
        raise PlatformError('COMMON_404', '记录不存在', 404)
    return entity


def bad(message: str):
    raise PlatformError('COMMON_400', message)


async def validate_menu(db: AsyncSession, current: service.Identity, entity: Menu, values: dict):
    parent_id = values.get('parent_id', entity.parent_id)
    visited = {entity.id}
    while parent_id:
        if parent_id in visited:
            bad('菜单不能形成循环')
        visited.add(parent_id)
        parent = await scoped(db, current, Menu, parent_id)
        parent_id = parent.parent_id
    path = values.get('path', entity.path)
    external = values.get('is_ext', entity.is_ext)
    if path and external and not path.lower().startswith(('https://', 'http://')):
        bad('外部链接只允许 HTTP(S)')
    if path and not external and (not path.startswith('/') or path.startswith('//')):
        bad('内部路径必须以单个 / 开头')


async def apply_values(db: AsyncSession, current: service.Identity, entity, body, *, creating: bool):
    values = body.model_dump(exclude_unset=True, by_alias=False)
    required = {User: ['username'], Role: ['name', 'code'], Menu: ['name']}[type(entity)]
    for field in required:
        if (creating and not values.get(field)) or (field in values and values[field] is None):
            bad(f'{field} 不能为空')
    nonnullable = {'status', 'type', 'order_no', 'is_disabled', 'is_ext', 'is_keepalive', 'is_show'}
    if any(values.get(field) is None for field in nonnullable & values.keys()):
        bad('必填字段不能为 null')
    if isinstance(entity, User):
        password = values.pop('password', None)
        plaintext = password.get_secret_value() if password else None
        if creating and not plaintext:
            bad('新建用户必须提供密码')
        # user_admin special-casing removed: ADMIN role is per‑organization.
        if plaintext:
            # The account is the single owner of the password hash (migration 0028); the
            # transient attribute is carried until ``ensure_account_for_user`` below
            # materialises the global account and receives the hash.
            entity.password_hash = await asyncio.to_thread(service.hash_password, plaintext)
            if not creating:
                await db.execute(update(Session).where(Session.user_id == entity.id).values(revoked_at=now_ms()))
        if values.get('status') == 0 and not creating:
            await db.execute(update(Session).where(Session.user_id == entity.id).values(revoked_at=now_ms()))
    if isinstance(entity, Role):
        if not creating and entity.builtin:
            bad('内置角色不可编辑')
        if creating and values.get('code') in {'ADMIN', 'USER', 'OPS', 'ANALYST'}:
            bad('内置角色代码不可复用')
    if isinstance(entity, Menu):
        if values.get('parent_id') == '':
            values['parent_id'] = None
        await validate_menu(db, current, entity, values)
    for key, value in values.items():
        setattr(entity, key, value)
    entity.updater = current.principal.subject_id
    await db.flush()
    if isinstance(entity, User) and plaintext:
        # Provision after the flush: ensure_account_for_user flushes itself and
        # needs the user's id/email, so a half-filled new row must not reach it.
        account = await service.ensure_account_for_user(db, entity)
        account.password_hash = entity.password_hash
        await db.flush()


def register_crud(path: str, model, input_type, dto_type, permission: str):
    # Three concrete auth entities share the frontend's identical CRUD contract.
    async def list_items(db: DB, current: Current):
        require_permission(current.principal, permission)
        order = [model.order_no, model.name] if model is Menu else [model.create_time.desc(), model.id]
        entities = await db.scalars(select(model).where(
            model.organization_id == current.principal.organization_id,
        ).order_by(*order))
        return ok([dto_type.model_validate(entity) for entity in entities])

    async def detail(entity_id: str, db: DB, current: Current):
        require_permission(current.principal, permission)
        return ok(dto_type.model_validate(await scoped(db, current, model, entity_id)))

    async def create(body: input_type, db: DB, current: Current):
        require_permission(current.principal, permission)
        entity = model(organization_id=current.principal.organization_id,
                       creator=current.principal.subject_id)
        db.add(entity)
        # Do not autoflush a partial new entity while validating foreign keys.
        with db.no_autoflush:
            await apply_values(db, current, entity, body, creating=True)
        return ok(True)

    async def edit(entity_id: str, body: input_type, db: DB, current: Current):
        require_permission(current.principal, permission)
        entity = await scoped(db, current, model, entity_id)
        await apply_values(db, current, entity, body, creating=False)
        return ok(True)

    async def remove(entity_id: str, db: DB, current: Current):
        require_permission(current.principal, permission)
        entity = await scoped(db, current, model, entity_id)
        if (model is Role and entity.builtin) or (model is User and entity.id == 'user_admin' and entity.organization_id == current.principal.organization_id):
            bad('内置角色或本组织的引导管理员不可删除')
        if model is Menu:
            if await db.scalar(select(Menu.id).where(Menu.parent_id == entity.id).limit(1)):
                bad('请先删除子菜单')
            await db.execute(delete(RoleMenu).where(RoleMenu.menu_id == entity.id))
        if model is User:
            # Login provisions the account membership; drop it with its user so the
            # foreign key (no ON DELETE CASCADE in 0022) does not block deletion.
            await db.execute(delete(UserOrganization).where(
                UserOrganization.user_id == entity.id,
            ))
        await db.delete(entity)
        await db.flush()
        return ok(True)

    for method, suffix, endpoint in [
        ('GET', '', list_items), ('GET', '/{entity_id}', detail), ('POST', '', create),
        ('PUT', '/{entity_id}', edit), ('DELETE', '/{entity_id}', remove),
    ]:
        router.add_api_route(f'/{path}{suffix}', endpoint, methods=[method],
                             name=f'{path}_{endpoint.__name__}')


register_crud('users', User, UserInput, UserDTO, 'langnexa:user:list')
register_crud('roles', Role, RoleInput, RoleDTO, 'langnexa:role:list')
register_crud('menus', Menu, MenuInput, MenuDTO, 'langnexa:menu:list')


@router.get('/user-roles')
async def user_roles(db: DB, current: Current):
    require_permission(current.principal, 'langnexa:user:list')
    rows = (await db.execute(select(UserRole).join(User, User.id == UserRole.user_id)
                            .join(Role, Role.id == UserRole.role_id).where(
        User.organization_id == current.principal.organization_id,
        Role.organization_id == current.principal.organization_id,
    ))).scalars()
    return ok([{'userId': row.user_id, 'roleId': row.role_id} for row in rows])


async def change_user_role(body: UserRoleInput, db: DB, current: Current, *, remove: bool):
    require_permission(current.principal, 'langnexa:user:list')
    await scoped(db, current, User, body.user_id)
    await scoped(db, current, Role, body.role_id)
    relation = await db.get(UserRole, (body.user_id, body.role_id))
    if remove:
        # Prevent removing the ADMIN role from the bootstrap admin of the current org.
        if body.user_id == 'user_admin' and body.role_id == 'role_admin':
            # Verify the user belongs to the current organization
            user = await scoped(db, current, User, body.user_id)
            if user.organization_id == current.principal.organization_id:
                bad('不可撤销本组织引导管理员的内置角色')
        if relation:
            await db.delete(relation)
    elif relation is None:
        db.add(UserRole(
            organization_id=current.principal.organization_id,
            user_id=body.user_id, role_id=body.role_id,
        ))
    await db.flush()
    return ok(True)


@router.post('/user-roles')
async def grant_role(body: UserRoleInput, db: DB, current: Current):
    return await change_user_role(body, db, current, remove=False)


@router.delete('/user-roles')
async def revoke_role(body: UserRoleInput, db: DB, current: Current):
    return await change_user_role(body, db, current, remove=True)


@router.get('/role-menus')
async def role_menus(db: DB, current: Current):
    require_permission(current.principal, 'langnexa:role:list')
    rows = (await db.execute(select(RoleMenu).join(Role, Role.id == RoleMenu.role_id)
                            .join(Menu, Menu.id == RoleMenu.menu_id).where(
        Role.organization_id == current.principal.organization_id,
        Menu.organization_id == current.principal.organization_id,
    ))).scalars()
    return ok([{'roleId': row.role_id, 'menuId': row.menu_id} for row in rows])


async def change_role_menu(body: RoleMenuInput, db: DB, current: Current, *, remove: bool):
    require_permission(current.principal, 'langnexa:role:list')
    role = await scoped(db, current, Role, body.role_id)
    await scoped(db, current, Menu, body.menu_id)
    # Only prevent editing the built‑in ADMIN role of the current organization.
    if role.id == 'role_admin' and role.organization_id == current.principal.organization_id:
        bad('本组织内置管理员的全部权限不可编辑')
    relation = await db.get(RoleMenu, (body.role_id, body.menu_id))
    if remove and relation:
        await db.delete(relation)
    elif not remove and relation is None:
        db.add(RoleMenu(
            organization_id=role.organization_id,
            role_id=body.role_id, menu_id=body.menu_id,
        ))
    await db.flush()
    return ok(True)


@router.post('/role-menus')
async def grant_menu(body: RoleMenuInput, db: DB, current: Current):
    return await change_role_menu(body, db, current, remove=False)


@router.delete('/role-menus')
async def revoke_menu(body: RoleMenuInput, db: DB, current: Current):
    return await change_role_menu(body, db, current, remove=True)
