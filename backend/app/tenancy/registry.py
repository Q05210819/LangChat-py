"""Registry of mapped models for tenant filtering.

Startup‑time assertion that every mapped model is either:
- TENANT_MODELS (has an ``organization_id`` column)
- GLOBAL_TABLES (no org column and serves global functions)
- PARENT_SCOPED_TABLES (no org column today but will get one in Wave 1‑F)

When a model is registered here, the ``do_orm_execute`` event can safely
filter SELECT/UPDATE/DELETE statements for TENANT_MODELS and log warnings
for PARENT_SCOPED_TABLES in shadow mode.

If the assertion fails at startup, the application will not run.
"""
import logging
from collections.abc import Set
from typing import Type

from sqlalchemy import inspect
from sqlalchemy.orm import DeclarativeBase, Mapper

from app.db import Base
from app.tenancy.context import TenantContext

logger = logging.getLogger(__name__)

# --- Model categorization ----------------------------------------------------

# Models that already have an organization_id column and can be filtered.
TENANT_MODELS: Set[Type[DeclarativeBase]] = set()

# Models that lack organization_id because they serve truly global functions.
# These are exempt from filtering forever.
GLOBAL_TABLES: Set[Type[DeclarativeBase]] = set()

# Models that today lack organization_id but will receive it in Wave 1‑F.
# While the column is absent, shadow‑mode filtering logs a warning but does
# not rewrite the query.
PARENT_SCOPED_TABLES: Set[Type[DeclarativeBase]] = set()

# --- Startup assertion -------------------------------------------------------

def _all_mapped_classes() -> list[Type[DeclarativeBase]]:
    """Return all classes that are registered with Base's metadata."""
    classes = []
    for value in Base.registry._class_registry.values():
        # Skip _ModuleMarker and other non‑class objects.
        if isinstance(value, type) and hasattr(value, '__tablename__'):
            classes.append(value)
    return classes


def assert_all_models_classified() -> None:
    """Raise RuntimeError if any mapped class is not in one of the three sets."""
    missing = []
    for cls in _all_mapped_classes():
        if cls in TENANT_MODELS or cls in GLOBAL_TABLES or cls in PARENT_SCOPED_TABLES:
            continue
        missing.append(f"{cls.__module__}.{cls.__name__}")
    if missing:
        raise RuntimeError(
            f"{len(missing)} mapped models are not registered for tenant filtering. "
            "Each model must be added to TENANT_MODELS, GLOBAL_TABLES, or "
            "PARENT_SCOPED_TABLES in app/tenancy/registry.py:\n"
            + "\n".join(f"  - {name}" for name in sorted(missing))
        )


def startup_registration() -> None:
    """Register every model based on its column presence.

    Called from app/main.py after the ORM is fully loaded. The registration
    populates the three sets and calls assert_all_models_classified().
    """
    for cls in _all_mapped_classes():
        mapper: Mapper = inspect(cls)
        has_org = any(
            col.name == "organization_id" for col in mapper.columns
        )
        if has_org:
            TENANT_MODELS.add(cls)
        else:
            # Placeholder: treat as parent‑scoped for now.
            # In Wave 1‑F we will move appropriate models to TENANT_MODELS.
            PARENT_SCOPED_TABLES.add(cls)

    # Global‑only tables (never get an org column)
    global_tables = {
        # Accounts are global users, not tenant‑scoped.
        "Account",
        # Organizations themselves have no organization_id.
        "Organization",
        # The join table linking accounts to organizations.
        "UserOrganization",
        # Account‑level trial grants (global).
        "AccountTrialGrant",
        # Email verification tokens are keyed by account, not organization.
        "EmailVerificationToken",
        # Billing catalogue is shared by every tenant.
        "Plan",
        "PlanQuota",
        # Platform-wide scheduler watermark (no tenant data).
        "BillingSchedulerState",
    }
    for cls in list(PARENT_SCOPED_TABLES):
        if cls.__name__ in global_tables:
            PARENT_SCOPED_TABLES.remove(cls)
            GLOBAL_TABLES.add(cls)

    logger.info(
        "Tenant registry ready: %d tenant‑scoped, %d global, %d parent‑scoped",
        len(TENANT_MODELS), len(GLOBAL_TABLES), len(PARENT_SCOPED_TABLES),
    )
    assert_all_models_classified()


# --- Runtime helpers ---------------------------------------------------------

def is_tenant_model(entity: Type[DeclarativeBase] | DeclarativeBase) -> bool:
    """Return True if the model (or its class) has an organization_id column."""
    cls = entity if isinstance(entity, type) else type(entity)
    return cls in TENANT_MODELS


def is_global_model(entity: Type[DeclarativeBase] | DeclarativeBase) -> bool:
    """Return True if the model serves global functions."""
    cls = entity if isinstance(entity, type) else type(entity)
    return cls in GLOBAL_TABLES


def should_filter_for_context(
    context: TenantContext | None, model: Type[DeclarativeBase]
) -> bool:
    """Return True if an ORM statement for ``model`` must be tenant-filtered.

    Enforcement is fail-closed: a tenant-scoped model is filtered whenever a non-bypass
    context is present. Statements issued with *no* context are rejected outright by the
    ``do_orm_execute`` filter itself (``TENANCY_CONTEXT_MISSING``), not handled here.
    """
    if context is None or context.is_bypass:
        return False
    return model in TENANT_MODELS