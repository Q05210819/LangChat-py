"""Idempotent tenant-isolation startup wiring (SaaS Wave 5-C).

Shared by the FastAPI lifespan and Celery worker bootstrap so a worker process
that never ran the API lifespan still classifies models and installs the ORM
filter.
"""

from __future__ import annotations

import logging

from app.tenancy.filter import TENANCY_ENFORCE
from app.tenancy.registry import startup_registration

logger = logging.getLogger(__name__)


def install_tenancy() -> None:
    """Classify models and install the tenant filter (safe to call repeatedly)."""
    startup_registration()
    if TENANCY_ENFORCE:
        logger.info('Tenant filtering is ENABLED (fail-closed enforcement)')
    else:
        logger.warning('Tenant filtering is DISABLED (legacy/test mode)')


__all__ = ['install_tenancy']