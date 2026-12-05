"""Tenant correlation environment for child processes (SaaS Wave 5-C).

Only these three identifiers are exported; never tokens, account ids or request
bodies.  Values are omitted when unset so a process cannot inherit a stale id.
"""

from __future__ import annotations

from app.api.errors import request_id_context
from app.observability.logging_context import job_id_context
from app.tenancy.context import current

ORGANIZATION_ID = 'LANGCHAT_ORGANIZATION_ID'
JOB_ID = 'LANGCHAT_JOB_ID'
REQUEST_ID = 'LANGCHAT_REQUEST_ID'


def tenant_env() -> dict[str, str]:
    """Return the whitelisted tenant ids that are currently set."""
    env: dict[str, str] = {}
    context = current()
    if context is not None and context.organization_id:
        env[ORGANIZATION_ID] = context.organization_id
    job_id = job_id_context.get()
    if job_id:
        env[JOB_ID] = job_id
    request_id = request_id_context.get()
    if request_id:
        env[REQUEST_ID] = request_id
    return env


__all__ = ['JOB_ID', 'ORGANIZATION_ID', 'REQUEST_ID', 'tenant_env']