"""Subscription lifecycle state machine and the durable billing tick (SaaS Wave 4-C).

The tick is a *pure function of the clock*: it reads every non-legacy subscription and
moves it along TRIALING → ACTIVE → PAST_DUE → SUSPENDED → CANCELED according to the
crossed deadlines. It is safe to call on every periodic wake-up:

* a ``billing_scheduler_state`` row is advanced with a conditional ``UPDATE`` whose
  ``rowcount`` elects exactly one runner among the processes sharing the database;
* each organization is processed in its own transaction, so one failure cannot roll the
  batch back;
* every transition writes a ``billing_events`` row under a deterministic
  ``external_event_id`` ``lifecycle:{org}:{from}->{to}:{period_key}`` and is itself
  guarded by the current status, so a repeated tick is a no-op, never a double charge or
  a second notification.

The legacy organization and any organization on the ``LEGACY`` plan are skipped: they
predate billing and must never be suspended or invoiced by the scheduler.

Usage windows already reset lazily through :func:`app.billing.entitlements.window_bounds`;
this tick only advances subscription billing periods.
"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.auth.entities import Organization, now_ms
from app.billing.entities import (
    BILLING_EVENT_LIFECYCLE,
    BILLING_EVENT_PLAN_CHANGED,
    BILLING_TASK_LIFECYCLE,
    INVOICE_STATUS_OPEN,
    PAYMENT_STATUS_SUCCEEDED,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_CANCELED,
    SUB_STATUS_INCOMPLETE,
    SUB_STATUS_PAST_DUE,
    SUB_STATUS_SUSPENDED,
    SUB_STATUS_TRIALING,
    BillingEvent,
    BillingSchedulerState,
    Invoice,
    Payment,
    Plan,
    Subscription,
)
from app.features.resolver import invalidate_feature_cache
from app.settings import Settings
from app.tenancy.context import tenant_bypass

DAY_MS = 86_400_000
_TERMINAL = (SUB_STATUS_CANCELED, SUB_STATUS_INCOMPLETE)
_CENT = Decimal('0.01')


async def _paid_since(db, organization_id: str, since: int) -> bool:
    found = await db.scalar(
        select(Payment.id).where(
            Payment.organization_id == organization_id,
            Payment.status == PAYMENT_STATUS_SUCCEEDED,
            Payment.paid_at.is_not(None),
            Payment.paid_at >= since,
        ).limit(1),
    )
    return found is not None


async def _emit(db, organization_id: str, event_type: str, key: str,
                payload: dict, now: int) -> bool:
    exists = await db.scalar(
        select(BillingEvent.id).where(BillingEvent.external_event_id == key),
    )
    if exists is not None:
        return False
    db.add(BillingEvent(
        organization_id=organization_id,
        provider='system',
        event_type=event_type,
        external_event_id=key,
        payload_json=json.dumps(payload, ensure_ascii=False),
        processed_at=now,
        create_time=now,
    ))
    return True


def _advance(subscription: Subscription, period_days: int) -> None:
    start = subscription.current_period_end
    subscription.current_period_start = start
    subscription.current_period_end = start + max(period_days, 1) * DAY_MS
    subscription.trial_ends_at = None


async def _move_to(
    db, subscription: Subscription, organization: Organization,
    from_status: str, to_status: str, *, period_key: int, now: int,
    reason: str, period_days: int,
) -> None:
    subscription.status = to_status
    subscription.update_time = now
    payload: dict[str, Any] = {
        'organizationId': subscription.organization_id,
        'from': from_status,
        'to': to_status,
        'reason': reason,
        'periodKey': period_key,
    }
    if to_status == SUB_STATUS_ACTIVE:
        _advance(subscription, period_days)
        organization.status = 'ACTIVE'
        organization.suspended_at = None
        payload['periodStart'] = subscription.current_period_start
        payload['periodEnd'] = subscription.current_period_end
    elif to_status == SUB_STATUS_SUSPENDED:
        organization.status = 'SUSPENDED'
        organization.suspended_at = organization.suspended_at or now
        payload['suspendedAt'] = organization.suspended_at
    elif to_status == SUB_STATUS_CANCELED:
        organization.status = 'SUSPENDED'
        payload['canceledAt'] = now
    key = f'lifecycle:{subscription.organization_id}:{from_status}->{to_status}:{period_key}'
    await _emit(
        db, subscription.organization_id, BILLING_EVENT_LIFECYCLE, key, payload, now,
    )
    invalidate_feature_cache(subscription.organization_id)


async def _process_subscription(
    db, subscription: Subscription, organization: Organization,
    *, now: int, settings: Settings,
) -> str:
    """Advance one subscription; return the transition label (or ``'none'``)."""
    status = subscription.status
    if status in _TERMINAL:
        return 'terminal'

    period_days = settings.billing_period_days
    period_key = subscription.current_period_end

    if status == SUB_STATUS_TRIALING:
        trial_end = subscription.trial_ends_at or subscription.current_period_end
        if now < trial_end:
            return 'none'
        if await _paid_since(db, subscription.organization_id, subscription.current_period_start):
            await _move_to(
                db, subscription, organization, status, SUB_STATUS_ACTIVE,
                period_key=trial_end, now=now, reason='trial_converted', period_days=period_days,
            )
            return 'trial_to_active'
        await _move_to(
            db, subscription, organization, status, SUB_STATUS_PAST_DUE,
            period_key=trial_end, now=now, reason='trial_expired', period_days=period_days,
        )
        return 'trial_to_past_due'

    if status == SUB_STATUS_ACTIVE:
        if now < subscription.current_period_end:
            return 'none'
        if subscription.cancel_at_period_end:
            await _move_to(
                db, subscription, organization, status, SUB_STATUS_CANCELED,
                period_key=period_key, now=now, reason='cancel_at_period_end',
                period_days=period_days,
            )
            return 'active_to_canceled'
        await _move_to(
            db, subscription, organization, status, SUB_STATUS_PAST_DUE,
            period_key=period_key, now=now, reason='period_unpaid', period_days=period_days,
        )
        return 'active_to_past_due'

    if status == SUB_STATUS_PAST_DUE:
        suspend_at = subscription.current_period_end + (
            settings.billing_grace_days + settings.billing_suspend_after_days
        ) * DAY_MS
        if now >= suspend_at:
            await _move_to(
                db, subscription, organization, status, SUB_STATUS_SUSPENDED,
                period_key=period_key, now=now, reason='grace_expired', period_days=period_days,
            )
            return 'past_due_to_suspended'
        if await _paid_since(db, subscription.organization_id, subscription.current_period_end):
            await _move_to(
                db, subscription, organization, status, SUB_STATUS_ACTIVE,
                period_key=period_key, now=now, reason='payment_received', period_days=period_days,
            )
            return 'past_due_to_active'
        return 'none'

    if status == SUB_STATUS_SUSPENDED:
        base = organization.suspended_at or subscription.current_period_end
        cancel_at = base + settings.billing_cancel_after_days * DAY_MS
        if now >= cancel_at:
            await _move_to(
                db, subscription, organization, status, SUB_STATUS_CANCELED,
                period_key=period_key, now=now, reason='suspended_expired', period_days=period_days,
            )
            return 'suspended_to_canceled'
        return 'none'

    return 'none'


async def run_billing_tick(
    database, now: int | None = None, *, settings: Settings | None = None,
) -> dict[str, Any]:
    """Run one lifecycle pass. Returns stats; ``elected=False`` means another runner won."""
    settings = settings or Settings()
    now = now_ms() if now is None else now
    interval = settings.billing_tick_seconds * 1000
    due = now - interval

    async with database.sessions.begin() as db:
        with tenant_bypass('billing.lifecycle: watermark election'):
            row = await db.get(BillingSchedulerState, BILLING_TASK_LIFECYCLE)
            if row is None:
                try:
                    async with db.begin_nested():
                        db.add(BillingSchedulerState(
                            task=BILLING_TASK_LIFECYCLE, last_run_ms=0, update_time=now,
                        ))
                        await db.flush()
                except IntegrityError:
                    pass
            result = await db.execute(
                update(BillingSchedulerState)
                .where(
                    BillingSchedulerState.task == BILLING_TASK_LIFECYCLE,
                    BillingSchedulerState.last_run_ms <= due,
                )
                .values(last_run_ms=now, update_time=now),
            )
            elected = (result.rowcount or 0) == 1

    if not elected:
        return {'elected': False, 'organizations': 0, 'transitions': {}, 'skipped': 'not_due'}

    async with database.sessions.begin() as db:
        with tenant_bypass('billing.lifecycle: enumerate tenants'):
            rows = (
                await db.execute(
                    select(Subscription.organization_id, Plan.code)
                    .join(Plan, Plan.id == Subscription.plan_id),
                )
            ).all()
            candidates = [(org_id, plan_code) for org_id, plan_code in rows]

    transitions: dict[str, int] = {}
    processed = 0
    legacy_skipped = 0
    for organization_id, plan_code in candidates:
        if organization_id == settings.default_organization_id or plan_code == 'LEGACY':
            legacy_skipped += 1
            continue
        async with database.sessions.begin() as db:
            with tenant_bypass(f'billing.lifecycle: advance {organization_id}'):
                subscription = await db.scalar(
                    select(Subscription).where(
                        Subscription.organization_id == organization_id,
                    ),
                )
                organization = await db.get(Organization, organization_id)
                if subscription is None or organization is None:
                    continue
                outcome = await _process_subscription(
                    db, subscription, organization, now=now, settings=settings,
                )
        processed += 1
        transitions[outcome] = transitions.get(outcome, 0) + 1

    return {
        'elected': True,
        'organizations': processed,
        'transitions': transitions,
        'legacySkipped': legacy_skipped,
        'skipped': None,
    }


# --- Proration ---------------------------------------------------------------


def prorate_amount(
    remaining_ms: int, period_ms: int, old_price, new_price,
) -> Decimal:
    """Deterministic mid-period adjustment ``remaining / period * price difference``."""
    if period_ms <= 0 or remaining_ms <= 0:
        return Decimal('0.00')
    ratio = Decimal(int(remaining_ms)) / Decimal(int(period_ms))
    diff = Decimal(str(new_price)) - Decimal(str(old_price))
    return (diff * ratio).quantize(_CENT, rounding=ROUND_HALF_UP)


async def record_plan_change(
    db, subscription: Subscription, new_plan: Plan, *,
    now: int, provider: str = 'system', currency: str = 'CNY',
) -> Decimal:
    """Record a mid-period plan change with its deterministic proration adjustment."""
    old_plan = await db.get(Plan, subscription.plan_id)
    remaining = max(0, subscription.current_period_end - now)
    period = subscription.current_period_end - subscription.current_period_start
    amount = prorate_amount(
        remaining, period,
        old_plan.price if old_plan is not None else 0,
        new_plan.price,
    )
    period_key = subscription.current_period_end
    key = f'plan.changed:{subscription.organization_id}:{new_plan.code}:{period_key}'
    written = await _emit(
        db, subscription.organization_id, BILLING_EVENT_PLAN_CHANGED, key,
        {
            'organizationId': subscription.organization_id,
            'fromPlan': old_plan.code if old_plan is not None else None,
            'toPlan': new_plan.code,
            'prorationAmount': str(amount),
            'currency': currency,
        },
        now,
    )
    if written and amount != 0:
        # A separate adjustment invoice keeps the metered invoice reconcilable: the
        # usage invoice must equal metered cost, so proration never mutates it.
        external_ref = f'proration:{subscription.organization_id}:{period_key}:{new_plan.code}'
        existing = await db.scalar(
            select(Invoice.id).where(Invoice.external_ref == external_ref),
        )
        if existing is None:
            db.add(Invoice(
                organization_id=subscription.organization_id,
                period_start=now, period_end=now, amount=amount, currency=currency,
                status=INVOICE_STATUS_OPEN, provider=provider, external_ref=external_ref,
                create_time=now,
            ))
    return amount