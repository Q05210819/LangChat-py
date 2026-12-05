from dataclasses import dataclass

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.principal import Principal
from app.db import Base


@dataclass(frozen=True)
class ResourceRef:
    kind: str
    id: str


_resource_models: dict[str, type[Base]] = {}


def register_resource(kind: str, model: type[Base]) -> None:
    """Domains register their actual entity; no duplicate ACL state is stored."""
    if kind in _resource_models and _resource_models[kind] is not model:
        raise ValueError(f'Resource kind already registered: {kind}')
    _resource_models[kind] = model


def resource_model(kind: str) -> type[Base] | None:
    """Return the mapped model registered for a resource kind, if any."""
    return _resource_models.get(kind)


def _granted_ids(principal: Principal, kind: str, action: str) -> list[str]:
    prefix = f'{kind}:{action}:'
    return [
        grant[len(prefix):] for grant in principal.grants
        if grant.startswith(prefix) and grant[len(prefix):]
    ]


def resource_predicate(model, principal: Principal, action: str, *, kind: str):
    if action not in {'read', 'use', 'update', 'delete', 'share'}:
        return false()
    if principal.kind == 'API_KEY':
        # Keys are never owners: only the exact resources resolved from the bound agent
        # revision are reachable, always inside the key's organization.
        allowed = _granted_ids(principal, kind, action)
        if not allowed:
            return false()
        return and_(
            model.organization_id == principal.organization_id,
            model.id.in_(allowed),
        )
    if not principal.user_id:
        return false()
    scope = model.owner_id == principal.user_id
    if kind != 'conversation' and action in {'read', 'use'} and hasattr(model, 'visibility'):
        scope = or_(scope, model.visibility == 'ORG')
    return and_(model.organization_id == principal.organization_id, scope)


async def authorize(
    db: AsyncSession, principal: Principal, action: str, resource: ResourceRef,
) -> None:
    model = _resource_models.get(resource.kind)
    if model is not None:
        # Local import breaks the policy <-> data_scope module cycle (data_scope imports
        # ``resource_predicate`` from here at import time). Point checks use the same
        # scope-aware predicate as list/get so department scope is not bypassed on a
        # single-resource check; widening stays limited to read/use inside
        # ``visible_predicate``.
        from app.auth.data_scope import visible_predicate

        allowed = await db.scalar(select(model.id).where(
            model.id == resource.id,
            await visible_predicate(db, model, principal, action, kind=resource.kind),
        ))
        if allowed is not None:
            return
    raise PlatformError('AUTH_403', '无权限访问', 403)


def require_permission(principal: Principal, permission: str) -> None:
    if principal.kind != 'USER' or permission not in principal.permissions:
        raise PlatformError('AUTH_403', '无权限访问', 403)
