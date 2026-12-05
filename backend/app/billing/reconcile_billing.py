"""Read-only billing reconciliation (SaaS Wave 4-D).

Two independent invariants are checked without writing anything:

* ``usage_events`` (append-only ledger) must sum to ``usage_counters`` (the hot
  aggregate) for every ``(organization, metric)``. Both are written by the single
  ``apply_usage`` writer, so a non-zero delta is a real bug, not normal variation.
* each local ``invoices`` row must match the metered cost of its ``[period_start,
  period_end)`` window. The fake provider echoes the same amount it was asked to charge,
  so a mismatch means the invoice and the ledger disagree.

The result is a plain dict an operator or a test can assert on.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import func, select

from app.auth.entities import now_ms
from app.billing.entities import (
    INVOICE_STATUS_VOID,
    Invoice,
    UsageCounter,
    UsageEvent,
)
from app.tenancy.context import tenant_bypass


async def _event_totals(db, organization_id: str | None):
    stmt = (
        select(
            UsageEvent.organization_id,
            UsageEvent.metric,
            func.coalesce(func.sum(UsageEvent.quantity), 0),
            func.coalesce(func.sum(UsageEvent.amount), 0),
        )
        .group_by(UsageEvent.organization_id, UsageEvent.metric)
    )
    if organization_id is not None:
        stmt = stmt.where(UsageEvent.organization_id == organization_id)
    return (await db.execute(stmt)).all()


async def _counter_totals(db, organization_id: str | None):
    stmt = (
        select(
            UsageCounter.organization_id,
            UsageCounter.metric,
            func.coalesce(func.sum(UsageCounter.used), 0),
            func.coalesce(func.sum(UsageCounter.cost_used), 0),
        )
        .group_by(UsageCounter.organization_id, UsageCounter.metric)
    )
    if organization_id is not None:
        stmt = stmt.where(UsageCounter.organization_id == organization_id)
    return (await db.execute(stmt)).all()


async def _metered_cost(db, organization_id: str, start: int, end: int) -> Decimal:
    total = await db.scalar(
        select(func.coalesce(func.sum(UsageEvent.amount), 0)).where(
            UsageEvent.organization_id == organization_id,
            UsageEvent.create_time >= start,
            UsageEvent.create_time < end,
        ),
    )
    return Decimal(str(total or 0))


async def reconcile_billing(
    database, *, organization_id: str | None = None, now: int | None = None,
) -> dict:
    """Return drift findings for usage counters and invoices. Performs no writes."""
    now = now_ms() if now is None else now
    async with database.sessions.begin() as db:
        with tenant_bypass('billing.reconcile: read-only cross-tenant ledger'):
            events = {(row[0], row[1]): (int(row[2] or 0), Decimal(str(row[3] or 0)))
                      for row in await _event_totals(db, organization_id)}
            counters = {(row[0], row[1]): (int(row[2] or 0), Decimal(str(row[3] or 0)))
                        for row in await _counter_totals(db, organization_id)}

            drift = []
            for key in sorted(set(events) | set(counters)):
                event_qty = events.get(key, (0, Decimal('0')))[0]
                counter_qty = counters.get(key, (0, Decimal('0')))[0]
                if event_qty != counter_qty:
                    drift.append({
                        'organizationId': key[0],
                        'metric': key[1],
                        'eventsQuantity': event_qty,
                        'countersUsed': counter_qty,
                        'delta': event_qty - counter_qty,
                    })

            invoice_stmt = select(Invoice).where(Invoice.status != INVOICE_STATUS_VOID)
            if organization_id is not None:
                invoice_stmt = invoice_stmt.where(Invoice.organization_id == organization_id)
            invoices = []
            for invoice in await db.scalars(invoice_stmt):
                metered = await _metered_cost(
                    db, invoice.organization_id, invoice.period_start, invoice.period_end,
                )
                invoiced = Decimal(str(invoice.amount or 0))
                invoices.append({
                    'organizationId': invoice.organization_id,
                    'periodStart': invoice.period_start,
                    'periodEnd': invoice.period_end,
                    'invoiceAmount': str(invoiced),
                    'meteredCost': str(metered.quantize(Decimal('0.000001'))),
                    'delta': str((metered - invoiced).quantize(Decimal('0.000001'))),
                    'status': invoice.status,
                    'matches': metered == invoiced,
                })

    return {
        'generatedAt': now,
        'drift': drift,
        'invoices': invoices,
        'consistent': not drift and all(item['matches'] for item in invoices),
    }