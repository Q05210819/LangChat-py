"""Append-only tenant lifecycle audit ledger helpers.

``aigc_tenant_lifecycle_event`` deliberately has no foreign key to ``organizations``:
these rows are the durable record of a deactivation, deletion or erasure and must survive
the organization row being physically removed by the purge job. It is still tenant-scoped:
migration 0033 enables and forces RLS on it and creates the
``aigc_tenant_lifecycle_event_tenant_isolation`` policy (``app.tenant_bypass`` or
``app.organization_id``). Access therefore goes through this helper with an explicit
``organization_id`` condition; cross-tenant maintenance must open an explicit
``tenant_bypass`` scope, exactly like the other tenant tables.
"""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.observability.metrics import inc_counter
from app.tenancy.entities import TenantLifecycleEvent


async def record_lifecycle_event(
    db: AsyncSession,
    organization_id: str,
    action: str,
    *,
    actor_account_id: str | None = None,
    request_id: str | None = None,
    reason: str | None = None,
    detail: dict | None = None,
    idempotency_key: str | None = None,
) -> TenantLifecycleEvent:
    """Insert one lifecycle event, returning the existing row for a repeated key."""
    if idempotency_key:
        existing = await db.scalar(select(TenantLifecycleEvent).where(
            TenantLifecycleEvent.organization_id == organization_id,
            TenantLifecycleEvent.idempotency_key == idempotency_key,
        ))
        if existing is not None:
            return existing
    event = TenantLifecycleEvent(
        organization_id=organization_id,
        action=action,
        actor_account_id=actor_account_id,
        request_id=request_id,
        reason=reason,
        detail_json=json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
        idempotency_key=idempotency_key,
    )
    db.add(event)
    await db.flush()
    # Additive low-cardinality metric; the action (DEACTIVATE/DELETE/…) is a controlled
    # enum, never a tenant id.
    inc_counter('tenant_lifecycle_actions_total', {'operation': action})
    return event


__all__ = ['record_lifecycle_event']