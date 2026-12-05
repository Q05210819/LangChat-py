"""Department data-scope resolver layered onto the phase-1 resource predicate.

Phase-1 ``resource_predicate`` already encodes the sharing axis (owner or ORG visibility,
inside the caller's organization). M1 adds *widening* scope grants on top of that base:

* ``ALL`` and ``SELF`` add nothing beyond the base predicate. ``ALL`` deliberately does not
  bypass PRIVATE/owner, and ``SELF`` is already covered by the base owner clause.
* ``DEPT`` widens to resources whose ``department_id`` is one of the caller's active
  memberships.
* ``DEPT_AND_SUB`` widens to those memberships plus every materialized descendant
  (``ancestor_path`` keeps the subtree query a plain ``IN`` without recursive SQL).
* ``CUSTOM`` reads an explicit typed filter (``departmentIds`` or ``ids``); anything else
  fails closed.

Scope widening only applies to the ``read``/``use`` actions, mirroring how phase-1 base
already withholds ORG visibility from ``update``/``delete``/``share``. Write actions stay
owner-only even when a department grant exists, so a ``DEPT`` grant can never become a write
escalation. Resources whose model has no ``department_id`` column (e.g. ``Skill``) fail
closed for department-based scopes instead of raising.

Because grants are additive (base OR scope), a grant can only widen the phase-1 base; it can
never hide a resource the base already exposes. Multiple grants combine as an intersection
(AND) of their widening predicates: a user-level grant and the union of the caller's role
grants are AND-ed when both exist. Unknown scope types and empty department sets fail closed.

This is intentionally narrower than the full WS10 scope matrix: strict intersection that can
*narrow* below the phase-1 base is deferred to the WS9 data authorization milestone.
"""

import json

from sqlalchemy import and_, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import (
    DataScopeGrant,
    Department,
    Role,
    UserDepartment,
    UserRole,
)
from app.auth.policy import resource_predicate
from app.auth.principal import Principal

SCOPE_TYPES = frozenset({'ALL', 'DEPT', 'DEPT_AND_SUB', 'SELF', 'CUSTOM'})


async def _role_ids(db: AsyncSession, principal: Principal) -> list[str]:
    if not principal.user_id:
        return []
    return list(await db.scalars(select(Role.id).join(
        UserRole, Role.id == UserRole.role_id,
    ).where(
        UserRole.user_id == principal.user_id,
        Role.organization_id == principal.organization_id,
    )))


async def _member_departments(
    db: AsyncSession, organization_id: str, user_id: str,
) -> set[str]:
    """Departments the user belongs to, restricted to their own organization.

    ``user_departments`` has no organization_id yet (Wave 1-F); the join to
    ``departments`` supplies the tenant binding so a stray membership row can
    never widen scope into another organization.
    """
    rows = await db.scalars(select(UserDepartment.department_id).join(
        Department, Department.id == UserDepartment.department_id,
    ).where(
        UserDepartment.user_id == user_id,
        Department.organization_id == organization_id,
    ))
    return set(rows)


async def _subtree_departments(
    db: AsyncSession, organization_id: str, roots: set[str],
) -> set[str]:
    """Root ids plus all descendants, using the materialized ``ancestor_path``."""
    if not roots:
        return set()
    departments = await db.scalars(select(Department).where(
        Department.organization_id == organization_id,
    ))
    allowed = set(roots)
    for department in departments:
        path = department.ancestor_path or ''
        if any(f'/{root}/' in path for root in roots):
            allowed.add(department.id)
    return allowed


def _custom_predicate(model, raw: str | None):
    try:
        parsed = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return false()
    if not isinstance(parsed, dict):
        return false()
    if isinstance(parsed.get('departmentIds'), list):
        if not hasattr(model, 'department_id'):
            return false()
        values = [str(item) for item in parsed['departmentIds'] if item]
        return model.department_id.in_(values) if values else false()
    if isinstance(parsed.get('ids'), list):
        values = [str(item) for item in parsed['ids'] if item]
        return model.id.in_(values) if values else false()
    return false()


def _grant_predicate(
    model, grant: DataScopeGrant, *, user_id: str, dept_all: set[str], dept_sub: set[str],
):
    scope_type = (grant.scope_type or '').upper()
    if scope_type in {'ALL', 'SELF'}:
        return None  # no widening beyond the phase-1 base predicate
    if scope_type == 'DEPT':
        if not hasattr(model, 'department_id'):
            return false()  # model cannot participate in department scope -> fail closed
        return model.department_id.in_(sorted(dept_all)) if dept_all else false()
    if scope_type == 'DEPT_AND_SUB':
        if not hasattr(model, 'department_id'):
            return false()
        return model.department_id.in_(sorted(dept_sub)) if dept_sub else false()
    if scope_type == 'CUSTOM':
        return _custom_predicate(model, grant.custom_scope_json)
    return false()


def _or_of(predicates: list):
    if not predicates:
        return None
    return predicates[0] if len(predicates) == 1 else or_(*predicates)


async def _scope_predicate(db: AsyncSession, model, principal: Principal, *, kind: str):
    user_id = principal.user_id
    role_ids = await _role_ids(db, principal)
    subject_clause = DataScopeGrant.subject_id == user_id
    if role_ids:
        subject_clause = or_(
            subject_clause,
            and_(
                DataScopeGrant.subject_type == 'ROLE',
                DataScopeGrant.subject_id.in_(role_ids),
            ),
        )
    grants = list(await db.scalars(select(DataScopeGrant).where(
        DataScopeGrant.organization_id == principal.organization_id,
        DataScopeGrant.resource_kind == kind,
        DataScopeGrant.subject_type.in_(('USER', 'ROLE')),
        subject_clause,
    )))
    if not grants:
        return None

    dept_all = await _member_departments(db, principal.organization_id, user_id)
    dept_sub = await _subtree_departments(db, principal.organization_id, dept_all)

    user_preds: list = []
    role_preds: list = []
    for grant in grants:
        predicate = _grant_predicate(
            model, grant, user_id=user_id, dept_all=dept_all, dept_sub=dept_sub,
        )
        if predicate is None:
            continue
        if grant.subject_type == 'USER' and grant.subject_id == user_id:
            user_preds.append(predicate)
        else:
            role_preds.append(predicate)

    levels = [level for level in (_or_of(user_preds), _or_of(role_preds)) if level is not None]
    if not levels:
        return None
    return levels[0] if len(levels) == 1 else and_(*levels)


async def visible_predicate(db: AsyncSession, model, principal: Principal, action: str, *,
                            kind: str):
    """Base resource predicate OR department/custom widening for ``read``/``use``.

    Scope widening is intentionally limited to read/use: write actions (``update``,
    ``delete``, ``share``) never widen beyond the phase-1 owner clause, so a data-scope
    grant cannot be leveraged into an edit/delete escalation.
    """
    base = resource_predicate(model, principal, action, kind=kind)
    if action not in {'read', 'use'}:
        return base
    if principal.kind != 'USER' or not principal.user_id:
        return base
    scope = await _scope_predicate(db, model, principal, kind=kind)
    if scope is None:
        return base
    # Defence in depth: the scope branches (department ids, custom ``ids``) are
    # ids only, so AND the tenant binding outside the OR. A grant can widen
    # visibility within the caller's organization but never across it.
    return and_(or_(base, scope), model.organization_id == principal.organization_id)
