"""Registry of mapped models for tenant filtering.

At startup every mapped class is classified explicitly; there is no implicit fallback.

- TENANT_MODELS: has an ``organization_id`` column, so ORM statements are filtered by
  organization.
- GLOBAL_TABLES: no org column and deliberately serves global functions.
- Parent-scoped: no org column; tenant isolation is inherited from a parent row and
  enforced by PostgreSQL RLS. Every such class must be listed by name in
  ``_PARENT_SCOPED_TABLE_NAMES``.

A mapped class that fits none of these categories is a configuration error: silently
leaving it unfiltered would fail open, so startup registration raises instead.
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

# Classes without organization_id whose tenant isolation is inherited from a parent row
# and enforced by PostgreSQL RLS. New entries require an explicit review: the ORM will
# not filter these tables, so the RLS policy must cover them.
_PARENT_SCOPED_TABLE_NAMES = frozenset()


def startup_registration() -> None:
    """Classify every mapped model explicitly and fail on anything unclassified."""
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        if any(col.name == 'organization_id' for col in mapper.columns):
            TENANT_MODELS.add(cls)
        elif cls.__name__ in _GLOBAL_TABLE_NAMES:
            GLOBAL_TABLES.add(cls)
        elif cls.__name__ in _PARENT_SCOPED_TABLE_NAMES:
            continue
        else:
            table_name = getattr(mapper.local_table, 'name', '<unknown>')
            raise RuntimeError(
                f'Unclassified mapped model {cls.__name__} (table {table_name}): '
                "add an 'organization_id' column for tenant filtering, or explicitly "
                'classify it in _GLOBAL_TABLE_NAMES or _PARENT_SCOPED_TABLE_NAMES in '
                'app/tenancy/registry.py'
            )

    logger.info(
        'Tenant registry ready: %d tenant-scoped, %d global',
        len(TENANT_MODELS), len(GLOBAL_TABLES),
    )
