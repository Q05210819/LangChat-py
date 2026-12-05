"""Idempotent tenant-isolation startup wiring (SaaS Wave 5-C).

Shared by the FastAPI lifespan and Celery worker bootstrap so a worker process
that never ran the API lifespan still classifies models and installs the ORM
filter.
"""

from __future__ import annotations

from app.tenancy.filter import install_tenant_filter
from app.tenancy.registry import startup_registration


def install_tenancy() -> None:
    """Classify models and install the tenant filter (safe to call repeatedly)."""
    startup_registration()
    install_tenant_filter()


__all__ = ['install_tenancy']