"""Immediate tenant lifecycle gate (SaaS Wave 5-B).

A request authenticated against a tenant whose ``lifecycle_state`` is not ``ACTIVE`` (or
whose ``deleted_at`` is set) is refused with ``ORGANIZATION_INACTIVE`` before any business
dependency runs. The check is a single primary-key read of the ``organizations`` row on
every request: no process-local cache, so a deactivation takes effect on the next request
rather than after a TTL.

Only ``lifecycle_state`` / ``deleted_at`` are consulted. Billing ``status`` and
``suspended_at`` are Wave 4's read-only-but-spend-blocked state and must keep working:
a SUSPENDED organization can still read ``/billing/usage`` and ``/billing/subscription``.

The allowlist below is path-based, not authentication-based: login, signup, the
organization switcher and the lifecycle/account endpoints themselves must remain reachable
so an owner can get back in and reactivate or cancel a deletion. Those endpoints are still
protected by their own owner/admin authorization.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import Organization
from app.tenancy.entities import LIFECYCLE_ACTIVE

INACTIVE_CODE = 'ORGANIZATION_INACTIVE'
INACTIVE_MESSAGE = '组织已停用或待删除，操作被拒绝'

# Exact paths that never consult the lifecycle gate.
_ALLOWED_EXACT = frozenset({
    '/health/live',
    '/health/ready',
    '/api/v1/auth/login',
    '/api/v1/auth/logout',
    '/api/v1/auth/organizations',
    '/api/v1/auth/switch-organization',
    '/api/v1/billing/webhook',
})

# Prefixes for flows that must work before a tenant is usable: signup/verification,
# invitations, the organization lifecycle surface, and account-level DSAR endpoints.
_ALLOWED_PREFIXES = (
    '/api/v1/auth/signup',
    '/api/v1/auth/invitations',
    '/api/v1/organizations/',
    '/api/v1/account/',
)


def path_allowed(path: str) -> bool:
    if path in _ALLOWED_EXACT:
        return True
    return any(path.startswith(prefix) for prefix in _ALLOWED_PREFIXES)


async def enforce_active(db: AsyncSession, organization_id: str) -> None:
    """Raise ``ORGANIZATION_INACTIVE`` unless the organization is currently usable."""
    if not organization_id:
        raise PlatformError(INACTIVE_CODE, INACTIVE_MESSAGE, 403)
    organization = await db.get(Organization, organization_id)
    if (
        organization is None
        or organization.lifecycle_state != LIFECYCLE_ACTIVE
        or organization.deleted_at is not None
    ):
        raise PlatformError(INACTIVE_CODE, INACTIVE_MESSAGE, 403)


__all__ = [
    'INACTIVE_CODE',
    'INACTIVE_MESSAGE',
    'enforce_active',
    'path_allowed',
]