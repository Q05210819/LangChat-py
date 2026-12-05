"""SQLAlchemy ORM event that enforces tenant isolation on every ORM statement.

In enforcement mode (the default) a statement that touches a tenant-scoped model
(one with an ``organization_id`` column) must run under a :class:`TenantContext`:

- With a context, SELECTs get ``with_loader_criteria(... organization_id == org)``;
  ORM UPDATE/DELETE get the same predicate appended to their WHERE clause, so a
  cross-tenant write affects zero rows.
- With no context, the statement fails closed with ``TENANCY_CONTEXT_MISSING``
  (HTTP 500 — a server-side bug, never a silent pass-through).
- With ``is_bypass`` (an explicit, inventoried ``tenant_bypass()`` block) the
  statement is left untouched.

Global models (no ``organization_id``) are never filtered. On PostgreSQL,
migration 0029 additionally enforces RLS as defense in depth.

Tests that predate enforcement opt out by flipping ``TENANCY_ENFORCE`` in
``tests/conftest.py``; the dedicated enforcement tests turn it back on.
"""
import logging
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session, with_loader_criteria

from app.api.errors import PlatformError
from app.tenancy.context import TenantContext, current
from app.tenancy.registry import TENANT_MODELS

logger = logging.getLogger(__name__)

# Strict enforcement is the product default. Only tests/deployments that have not yet
# migrated their call sites would turn this off, and doing so is loudly logged.
TENANCY_ENFORCE = True


def _assigned_mappers(execute_state: Any) -> list:
    """Every mapped class involved in the statement (primary first)."""
    mappers = []
    for mapper in getattr(execute_state, 'all_mappers', None) or ():
        if mapper is not None and mapper not in mappers:
            mappers.append(mapper)
    primary = execute_state.bind_mapper
    if primary is not None and primary not in mappers:
        mappers.insert(0, primary)
    return mappers


def _tenant_mappers(mappers: list) -> list:
    return [mapper for mapper in mappers if mapper.class_ in TENANT_MODELS]


def _raise_missing_context(mapper) -> None:
    table = mapper.class_.__table__.name
    raise PlatformError(
        'TENANCY_CONTEXT_MISSING',
        f'Tenant context is required to access {table}; no organization was set',
        500,
    )


def _apply_context_filter(execute_state: Any, mapper, context: TenantContext) -> None:
    """Rewrite the statement so it can only see/affect ``context.organization_id``."""
    criteria = mapper.class_.organization_id == context.organization_id
    if execute_state.is_select:
        execute_state.statement = execute_state.statement.options(
            with_loader_criteria(mapper.class_, criteria, include_aliases=True),
        )
    elif execute_state.is_update or execute_state.is_delete:
        execute_state.statement = execute_state.statement.where(criteria)


@event.listens_for(Session, 'do_orm_execute')
def tenant_filtering_listener(execute_state: Any) -> None:
    """Intercept ORM SELECT/UPDATE/DELETE before they reach the database."""
    if not TENANCY_ENFORCE:
        return
    if not (execute_state.is_select or execute_state.is_update or execute_state.is_delete):
        return
    if execute_state.is_column_load or execute_state.is_relationship_load:
        return

    mappers = _tenant_mappers(_assigned_mappers(execute_state))
    if not mappers:
        return

    context = current()
    if context is None:
        _raise_missing_context(mappers[0])
    if context.is_bypass:
        return

    for mapper in mappers:
        _apply_context_filter(execute_state, mapper, context)


def install_tenant_filter() -> None:
    """Install the tenant-filtering event listener (called from ``app/main.py``)."""
    if TENANCY_ENFORCE:
        logger.info('Tenant filtering is ENABLED (fail-closed enforcement)')
    else:
        logger.warning('Tenant filtering is DISABLED (legacy/test mode)')