"""Shared pytest configuration for the backend test suite.

Wave 2 flips ``app.tenancy.filter.TENANCY_ENFORCE`` to ``True`` by default: any ORM
statement against a tenant-scoped model must run under a ``TenantContext`` or it fails
closed with ``TENANCY_CONTEXT_MISSING``. The large body of tests written before
enforcement (auth, files, knowledge, jobs, ...) exercises services directly and through
the app without ever establishing a tenant context, so this autouse fixture switches the
strict enforcement off for them. The dedicated enforcement/RLS tests re-enable it, and
every test starts from a clean slate (no leaked tenant context, no stale feature cache).
"""

import pytest

import app.tenancy.filter as tenancy_filter
from app.features.resolver import clear_feature_cache
from app.tenancy.context import reset_context


@pytest.fixture(autouse=True)
def _permissive_tenancy(monkeypatch):
    """Run legacy tests with enforcement off; start each test with a clean slate.

    Enforcement tests opt back in with ``monkeypatch.setattr(tenancy_filter,
    'TENANCY_ENFORCE', True)`` inside the test body; ``monkeypatch`` restores the
    module default (``True``) on teardown regardless of ordering.
    """
    monkeypatch.setattr(tenancy_filter, 'TENANCY_ENFORCE', False)
    reset_context()
    clear_feature_cache()
    try:
        yield
    finally:
        reset_context()
        clear_feature_cache()
