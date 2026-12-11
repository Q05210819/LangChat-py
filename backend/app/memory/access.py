"""Owner/org access predicate for memory.

The generic ``resource_predicate`` keys organization sharing on a ``visibility`` column;
memory rows instead carry ``scope`` (PRIVATE/ORG). Reusing the generic predicate would
either drop org sharing entirely or grant it without the administrator policy, so memory
queries use this dedicated predicate. It is always evaluated in SQL, never by filtering a
result set after the fact.

Rules:

* only USER principals have memory; API keys never get cross-user grants;
* PRIVATE is owner-only for every action;
* ORG is readable/usable by the organization only when the server policy
  ``Settings.memory_org_sharing_enabled`` is on — flipping ``scope`` alone grants nothing;
* writes (update/delete/confirm) are owner-only regardless of scope.
"""

from __future__ import annotations

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import UserDepartment
from app.auth.principal import Principal
from app.memory.entities import MEMORY_ORG, Memory, MemorySetting

READ_ACTIONS = frozenset({'read', 'use'})
WRITE_ACTIONS = frozenset({'update', 'delete', 'confirm'})


def memory_predicate(principal: Principal, action: str, *, org_sharing_enabled: bool):
    """SQL clause selecting memory rows this principal may touch for ``action``."""
    if principal.kind != 'USER' or not principal.user_id:
        return false()
    owned = Memory.owner_id == principal.user_id
    if action in WRITE_ACTIONS:
        return and_(Memory.organization_id == principal.organization_id, owned)
    if action not in READ_ACTIONS:
        return false()
    shared = (
        and_(Memory.scope == MEMORY_ORG)
        if org_sharing_enabled
        else false()
    )
    return and_(
        Memory.organization_id == principal.organization_id,
        or_(owned, shared),
    )


def can_access(
    principal: Principal, memory: Memory, action: str, *, org_sharing_enabled: bool,
) -> bool:
    """Python mirror of :func:`memory_predicate` for one loaded row."""
    if principal.kind != 'USER' or not principal.user_id:
        return False
    if memory.organization_id != principal.organization_id:
        return False
    if memory.owner_id == principal.user_id:
        return True
    return (
        action in READ_ACTIONS
        and memory.scope == MEMORY_ORG
        and org_sharing_enabled
    )


def require_memory(
    principal: Principal, memory: Memory | None, action: str, *,
    org_sharing_enabled: bool,
) -> Memory:
    """Return the row or raise the same 404 for missing and invisible rows."""
    if memory is None or not can_access(
        principal, memory, action, org_sharing_enabled=org_sharing_enabled,
    ):
        raise PlatformError('MEMORY_NOT_FOUND', '记忆不存在', 404)
    return memory


async def setting_row(
    db: AsyncSession, organization_id: str, user_id: str,
) -> MemorySetting | None:
    """The user's opt-in row; absence means every memory feature is off."""
    return await db.scalar(select(MemorySetting).where(
        MemorySetting.user_id == user_id,
        MemorySetting.organization_id == organization_id,
    ))


async def primary_department(db: AsyncSession, user_id: str | None) -> str | None:
    """The user's primary department, used to stamp ORG-scoped memory."""
    if not user_id:
        return None
    row = await db.scalar(
        select(UserDepartment.department_id)
        .where(
            UserDepartment.user_id == user_id,
            UserDepartment.is_primary.is_(True),
        )
        .limit(1)
    )
    return row