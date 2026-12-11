"""Registry of mapped models for tenant filtering.

At startup every mapped class is classified by whether it carries an
``organization_id`` column:

- TENANT_MODELS: has the column, so ORM statements are filtered by organization.
- GLOBAL_TABLES: no org column and deliberately serves global functions.

Any other class is parent-scoped: it has no org column today, so the ORM leaves it
untouched and PostgreSQL RLS is the backstop.
"""
import logging
from collections.abc import Set
from typing import Type

from sqlalchemy.orm import DeclarativeBase

from app.db import Base

logger = logging.getLogger(__name__)

# Models that have an organization_id column and can be filtered.
TENANT_MODELS: Set[Type[DeclarativeBase]] = set()

# Models that lack organization_id because they serve truly global functions.
# These are exempt from filtering forever.
GLOBAL_TABLES: Set[Type[DeclarativeBase]] = set()

# Global-only tables (never get an org column).
_GLOBAL_TABLE_NAMES = frozenset({
    # Accounts are global users, not tenant-scoped.
    'Account',
    # Organizations themselves have no organization_id.
    'Organization',
    # The join table linking accounts to organizations.
    'UserOrganization',
    # Account-level trial grants (global).
    'AccountTrialGrant',
    # Email verification tokens are keyed by account, not organization.
    'EmailVerificationToken',
    # Billing catalogue is shared by every tenant.
    'Plan',
    'PlanQuota',
    # Platform-wide scheduler watermark (no tenant data).
    'BillingSchedulerState',
})


def startup_registration() -> None:
    """Classify every mapped model by the presence of an ``organization_id`` column."""
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        if any(col.name == 'organization_id' for col in mapper.columns):
            TENANT_MODELS.add(cls)
        elif cls.__name__ in _GLOBAL_TABLE_NAMES:
            GLOBAL_TABLES.add(cls)

    logger.info(
        'Tenant registry ready: %d tenant-scoped, %d global',
        len(TENANT_MODELS), len(GLOBAL_TABLES),
    )
