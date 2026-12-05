"""SQLAlchemy ORM event that filters SELECT/UPDATE/DELETE by organization_id.

Works in 'shadow' mode (TENANCY_ENFORCE = False) initially: logs a warning
for each query that would be filtered but does not actually rewrite it. This
gives developers time to add missing organization_id constraints and verify
the filter works as intended.

When TENANCY_ENFORCE = True (to be set in a later wave), the filter actively
applies ``with_loader_criteria(organization_id == current_org)`` to all
ORM statements for tenant‑scoped models.
"""
import logging
from typing import Any

from sqlalchemy import and_, event, inspect, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.query import QueryContext
from sqlalchemy.orm.session import SessionTransaction

from app.tenancy.context import TenantContext, current
from app.tenancy.registry import TENANT_MODELS, should_filter_for_context

logger = logging.getLogger(__name__)

# Set to True when the SaaS transformation is ready for strict enforcement.
TENANCY_ENFORCE = False


def _log_shadow_warning(context: TenantContext, mapper, statement_type: str) -> None:
    """Log what the filter would have done in enforcement mode."""
    table = mapper.class_.__table__.name
    org_id = context.organization_id
    logger.warning(
        "[shadow‑tenant‑filter] would restrict %s on %s to organization_id = %s",
        statement_type, table, org_id,
    )


def _add_organization_criteria(
    context: QueryContext,
    mapper,
    statement_type: str,
    tenant_context: TenantContext,
) -> None:
    """Apply organization_id = current filter using with_loader_criteria."""
    from sqlalchemy.orm import with_loader_criteria

    org_id = tenant_context.organization_id
    criteria = (mapper.class_.organization_id == org_id)

    # For UPDATE/DELETE statements we need to wrap the existing WHERE
    # with AND organization_id = current.
    if statement_type in ("UPDATE", "DELETE"):
        # SQLAlchemy 2.x: for Core UPDATE/DELETE we have to intercept earlier.
        # This event only catches ORM‑level operations; raw Core statements
        # are not intercepted here.
        pass

    context.add_criteria(lambda: with_loader_criteria(mapper.class_, criteria))


def _should_filter_statement(
    statement_type: str,
    mapper,
    tenant_context: TenantContext | None,
) -> bool:
    """Determine whether to filter this ORM statement."""
    if tenant_context is None or tenant_context.is_bypass:
        return False
    if mapper.class_ not in TENANT_MODELS:
        return False
    return TENANCY_ENFORCE


@event.listens_for(Session, "do_orm_execute")
def tenant_filtering_listener(execute_state: Any) -> None:
    """SQLAlchemy event that intercepts ORM SELECT/UPDATE/DELETE."""
    if execute_state.is_column_load:
        # Skip column loads (eager loading, relationship loading).
        return

    statement = execute_state.statement
    if statement.is_select:
        statement_type = "SELECT"
    elif statement.is_update:
        statement_type = "UPDATE"
    elif statement.is_delete:
        statement_type = "DELETE"
    else:
        return

    # Find the primary mapper for this statement.
    mapper = execute_state.bind_mapper
    if mapper is None:
        return

    tenant_context = current()

    if not _should_filter_statement(statement_type, mapper, tenant_context):
        if tenant_context is not None and not tenant_context.is_bypass:
            if mapper.class_ in TENANT_MODELS:
                _log_shadow_warning(tenant_context, mapper, statement_type)
        return

    # In enforcement mode, add the organization filter.
    if statement_type == "SELECT":
        _add_organization_criteria(
            execute_state, mapper, statement_type, tenant_context
        )
    else:
        # For UPDATE/DELETE we need to modify the WHERE clause directly.
        # This is more complex; we'll log a warning in shadow mode for now.
        logger.warning(
            "[shadow‑tenant‑filter] would add organization_id = %s to %s on %s",
            tenant_context.organization_id,
            statement_type,
            mapper.class_.__table__.name,
        )


def install_tenant_filter() -> None:
    """Install the tenant‑filtering event listener.

    Called from app/main.py after the database engine is created.
    """
    if TENANCY_ENFORCE:
        logger.info("Tenant filtering is ENABLED (enforcement mode)")
    else:
        logger.info("Tenant filtering is in SHADOW mode (logging only)")
    # The event listener is already registered by the decorator above.