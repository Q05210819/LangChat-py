"""Billing webhook and tenant billing read APIs (SaaS Waves 4-B / 4-D).

``POST /api/v1/billing/webhook`` is the provider-facing ingress. It is not a tenant
request: there is no bearer user, so it deliberately bypasses tenant authentication and
resolves the organization from the verified event itself. The ordering is write-then-act:

1. verify the raw body signature (401 on failure, 503 when unconfigured, 400 on shape);
2. insert ``billing_events`` for this ``external_event_id`` inside its own transaction;
3. a unique conflict means the delivery was already applied — return 200 and do nothing;
4. only the process that inserted the row applies the state change and stamps
   ``processed_at``; a failure rolls the insert back, so a provider retry can still work.

The tenant endpoints in this module are read-only. Charges and plan changes happen
through the provider or the operator CLI, never through a self-service tenant route.
"""

from __future__ import annotations

import json
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.errors import PlatformError, ok
from app.auth.entities import Organization, now_ms
from app.auth.router import DB, Current
from app.billing import entitlements
from app.billing.entities import (
    BILLING_EVENT_INVOICE_PAID,
    BILLING_EVENT_PAYMENT_FAILED,
    BILLING_EVENT_PLAN_CHANGED,
    BILLING_EVENT_SUBSCRIPTION_UPDATED,
    INVOICE_STATUS_PAID,
    PAYMENT_STATUS_FAILED,
    PAYMENT_STATUS_SUCCEEDED,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_PAST_DUE,
    SUB_STATUS_SUSPENDED,
    SUB_STATUSES,
    BillingEvent,
    Invoice,
    Payment,
    Plan,
    Subscription,
)
from app.billing.lifecycle import record_plan_change
from app.features.resolver import invalidate_feature_cache
from app.tenancy.context import tenant_bypass

router = APIRouter(prefix='/api/v1/billing', tags=['billing'])
WEBHOOK_SIGNATURE_HEADER = 'X-Billing-Signature'


def _now(event: dict, now: int) -> int:
    value = event.get('occurred_at') or event.get('occurredAt')
    return int(value) if value else now


def _money(value, default='0') -> Decimal:
    try:
        return Decimal(str(value if value is not None else default))
    except (InvalidOperation, ValueError) as exc:
        raise PlatformError('BILLING_WEBHOOK_INVALID', '金额字段不合法') from exc


def _period(event: dict, subscription: Subscription, now: int, days: int) -> tuple[int, int]:
    start = int(event.get('period_start') or event.get('periodStart') or now)
    end = event.get('period_end') or event.get('periodEnd')
    if end:
        return start, int(end)
    if subscription is not None and subscription.current_period_end > start:
        return start, subscription.current_period_end
    return start, start + max(days, 1) * 86400 * 1000


async def _resolve_plan(db, event: dict) -> Plan | None:
    code = event.get('plan_code') or event.get('planCode')
    if not code:
        return None
    plan = await db.scalar(select(Plan).where(Plan.code == str(code)))
    if plan is None:
        raise PlatformError('BILLING_PLAN_UNKNOWN', f'套餐不存在 {code}')
    return plan


async def _record_payment(
    db, organization_id: str, invoice: Invoice | None, event: dict,
    *, status: str, amount: Decimal, currency: str, provider: str,
    external_ref: str, paid_at: int,
) -> None:
    existing = await db.scalar(
        select(Payment.id).where(Payment.external_ref == external_ref),
    )
    if existing is None:
        db.add(Payment(
            organization_id=organization_id,
            invoice_id=invoice.id if invoice is not None else None,
            amount=amount, currency=currency, status=status,
            provider=provider, external_ref=external_ref, paid_at=paid_at,
            create_time=paid_at,
        ))


async def apply_webhook_event(
    db, provider: str, event: dict, *, now: int | None = None,
    period_days: int = 30,
) -> str:
    """Apply one already-deduplicated event. Returns the applied action label."""
    now = now_ms() if now is None else now
    occurred = _now(event, now)
    organization_id = str(event['organization_id'])
    event_type = str(event['event_type'])

    organization = await db.get(Organization, organization_id)
    if organization is None:
        raise PlatformError('ORG_NOT_FOUND', 'webhook 指向的组织不存在', 404)

    subscription = await db.scalar(
        select(Subscription).where(Subscription.organization_id == organization_id),
    )
    event_ref = str(event['external_event_id'])
    plan = await _resolve_plan(db, event)
    payload_ref = event.get('subscription_external_ref') or event.get('external_ref')

    if event_type == BILLING_EVENT_PLAN_CHANGED:
        if subscription is None:
            raise PlatformError('BILLING_SUBSCRIPTION_MISSING', '订阅不存在', 404)
        if plan is None:
            raise PlatformError('BILLING_WEBHOOK_INVALID', 'plan.changed 缺少套餐')
        # Proration is computed against the *old* plan, so record before reassigning.
        await record_plan_change(
            db, subscription, plan, now=now, provider=provider,
            currency=plan.currency or 'CNY',
        )
        subscription.plan_id = plan.id
        organization.plan_id = plan.id
        invalidate_feature_cache(organization_id)
        return 'plan_changed'

    if event_type in {
        BILLING_EVENT_SUBSCRIPTION_UPDATED, 'subscription.canceled',
    }:
        if subscription is None:
            raise PlatformError('BILLING_SUBSCRIPTION_MISSING', '订阅不存在', 404)
        requested = event.get('status') or (
            'CANCELED' if event_type == 'subscription.canceled' else None
        )
        if requested is not None:
            requested = str(requested).upper()
            if requested not in SUB_STATUSES:
                raise PlatformError('BILLING_STATUS_UNKNOWN', f'未知订阅状态 {requested}')
            subscription.status = requested
        if plan is not None:
            subscription.plan_id = plan.id
            organization.plan_id = plan.id
        if 'cancel_at_period_end' in event or 'cancelAtPeriodEnd' in event:
            subscription.cancel_at_period_end = bool(
                event.get('cancel_at_period_end', event.get('cancelAtPeriodEnd'))
            )
        if payload_ref:
            subscription.external_ref = str(payload_ref)
        subscription.provider = provider
        subscription.update_time = now
        if subscription.status == SUB_STATUS_ACTIVE:
            organization.status = 'ACTIVE'
            organization.suspended_at = None
        elif subscription.status == SUB_STATUS_SUSPENDED:
            organization.status = 'SUSPENDED'
            organization.suspended_at = organization.suspended_at or occurred
        invalidate_feature_cache(organization_id)
        return 'subscription_updated'

    if event_type == BILLING_EVENT_INVOICE_PAID:
        if subscription is None:
            raise PlatformError('BILLING_SUBSCRIPTION_MISSING', '订阅不存在', 404)
        start, end = _period(event, subscription, occurred, period_days)
        amount = _money(event.get('amount'))
        currency = str(event.get('currency') or 'CNY')
        invoice = await db.scalar(
            select(Invoice).where(
                Invoice.organization_id == organization_id,
                Invoice.period_start == start,
            ),
        )
        if invoice is None:
            invoice = Invoice(
                organization_id=organization_id, period_start=start, period_end=end,
                amount=amount, currency=currency, status=INVOICE_STATUS_PAID,
                provider=provider, external_ref=event_ref, create_time=now,
            )
            db.add(invoice)
            await db.flush()
        else:
            invoice.amount = amount
            invoice.period_end = end
            invoice.status = INVOICE_STATUS_PAID
            invoice.provider = provider
            invoice.external_ref = event_ref
        subscription.status = SUB_STATUS_ACTIVE
        subscription.current_period_start = start
        subscription.current_period_end = end
        subscription.trial_ends_at = None
        subscription.provider = provider
        if payload_ref:
            subscription.external_ref = str(payload_ref)
        subscription.update_time = now
        if plan is not None:
            subscription.plan_id = plan.id
            organization.plan_id = plan.id
        organization.status = 'ACTIVE'
        organization.suspended_at = None
        await _record_payment(
            db, organization_id, invoice, event,
            status=PAYMENT_STATUS_SUCCEEDED, amount=amount, currency=currency,
            provider=provider, external_ref=event_ref, paid_at=occurred,
        )
        invalidate_feature_cache(organization_id)
        return 'invoice_paid'

    if event_type == BILLING_EVENT_PAYMENT_FAILED:
        if subscription is None:
            raise PlatformError('BILLING_SUBSCRIPTION_MISSING', '订阅不存在', 404)
        amount = _money(event.get('amount'))
        currency = str(event.get('currency') or 'CNY')
        invoice = await db.scalar(
            select(Invoice).where(
                Invoice.organization_id == organization_id,
                Invoice.period_start == subscription.current_period_start,
            ),
        )
        subscription.status = SUB_STATUS_PAST_DUE
        subscription.provider = provider
        subscription.update_time = now
        await _record_payment(
            db, organization_id, invoice, event,
            status=PAYMENT_STATUS_FAILED, amount=amount, currency=currency,
            provider=provider, external_ref=event_ref, paid_at=occurred,
        )
        invalidate_feature_cache(organization_id)
        return 'payment_failed'

    # An unknown event is stored for audit but changes no billing state. Providers add
    # event kinds over time; retrying forever on one we do not understand is worse.
    return 'ignored'


@router.post('/webhook')
async def billing_webhook(request: Request):
    """Verify, deduplicate and apply one provider delivery (no tenant auth)."""
    settings = request.app.state.settings
    provider = request.app.state.billing_provider
    raw_body = await request.body()
    event = provider.verify_webhook(
        raw_body, request.headers.get(WEBHOOK_SIGNATURE_HEADER),
    )
    organization_id = str(event['organization_id'])
    event_type = str(event['event_type'])
    event_ref = str(event['external_event_id'])
    now = now_ms()

    async with request.app.state.database.sessions.begin() as db:
        with tenant_bypass('billing webhook: provider delivery is not a tenant request'):
            try:
                async with db.begin_nested():
                    db.add(BillingEvent(
                        organization_id=organization_id,
                        provider=provider.name,
                        event_type=event_type,
                        external_event_id=event_ref,
                        payload_json=json.dumps(event, ensure_ascii=False),
                        create_time=now,
                    ))
                    await db.flush()
            except IntegrityError:
                # Another delivery of the same provider event already inserted the row.
                return ok({'status': 'duplicate', 'externalEventId': event_ref})

            applied = await apply_webhook_event(
                db, provider.name, event, now=now,
                period_days=settings.billing_period_days,
            )
            row = await db.scalar(
                select(BillingEvent).where(
                    BillingEvent.external_event_id == event_ref,
                ),
            )
            row.processed_at = now

    return ok({
        'status': applied,
        'externalEventId': event_ref,
        'eventType': event_type,
    })


def _redact(ref: str | None) -> str | None:
    """Never echo a provider reference in full; keep only a short suffix for support."""
    if not ref:
        return None
    return '****' + ref[-4:] if len(ref) > 4 else '****'


def _feature_map(plan: Plan | None) -> dict:
    if plan is None:
        return {}
    try:
        data = json.loads(plan.features_json or '{}')
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@router.get('/subscription')
async def get_subscription(db: DB, current: Current):
    """The caller organization's plan, status and period. Read-only; SUSPENDED allowed."""
    organization_id = current.principal.organization_id
    subscription = await entitlements.resolve_subscription(db, organization_id)
    plan = await entitlements.resolve_plan(db, organization_id, subscription=subscription)
    return ok({
        'plan': {
            'code': plan.code, 'name': plan.name,
            'features': _feature_map(plan),
        } if plan is not None else None,
        'status': subscription.status if subscription is not None else 'NONE',
        'currentPeriodStart': (
            subscription.current_period_start if subscription is not None else None
        ),
        'currentPeriodEnd': (
            subscription.current_period_end if subscription is not None else None
        ),
        'trialEndsAt': subscription.trial_ends_at if subscription is not None else None,
        'seats': subscription.seats if subscription is not None else 0,
        'cancelAtPeriodEnd': bool(subscription.cancel_at_period_end)
        if subscription is not None else False,
        'currency': plan.currency if plan is not None else 'CNY',
        'provider': subscription.provider if subscription is not None else None,
        'externalRef': _redact(subscription.external_ref) if subscription is not None else None,
    })


@router.get('/usage')
async def get_usage(db: DB, current: Current):
    """Per-metric usage against the plan's quotas for the current period. Read-only."""
    organization_id = current.principal.organization_id
    subscription = await entitlements.resolve_subscription(db, organization_id)
    plan = await entitlements.resolve_plan(db, organization_id, subscription=subscription)
    now = now_ms()
    if subscription is not None:
        period_start, period_end = (
            subscription.current_period_start, subscription.current_period_end,
        )
    else:
        period_start, period_end = entitlements.window_bounds('MONTH', now)

    items = []
    if plan is not None:
        quotas = await entitlements.plan_quotas(db, plan)
        for metric, quota in sorted(quotas.items()):
            used = await entitlements.current_used(db, organization_id, metric, quota, now=now)
            items.append({
                'metric': metric,
                'label': entitlements.metric_label(metric),
                'used': used,
                'limit': int(quota.limit_value),
                'window': quota.window_kind,
                'overagePolicy': quota.overage_policy,
            })
    return ok({
        'periodStart': period_start,
        'periodEnd': period_end,
        'currency': plan.currency if plan is not None else 'CNY',
        'items': items,
    })