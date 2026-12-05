"""Manual plan grant and the operator CLI (SaaS Wave 4-B).

A platform operator can put an organization on a plan without a payment provider. This is
the supported path for a deployment that has not configured Stripe/Paddle: it is an
explicit human action, not a fake checkout.

``grant_plan`` is idempotent in three ways: the one-subscription-per-organization unique
row is upserted rather than duplicated, ``organizations.plan_id`` mirrors the result, and
the ``plan.changed`` ledger row uses a deterministic ``external_event_id`` so replaying
the same grant with the same ``now`` writes no second event.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import Organization, now_ms
from app.billing.entities import (
    BILLING_EVENT_PLAN_CHANGED,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_CANCELED,
    SUB_STATUS_PAST_DUE,
    SUB_STATUS_SUSPENDED,
    SUB_STATUS_TRIALING,
    BillingEvent,
    Plan,
    Subscription,
)
from app.features.resolver import invalidate_feature_cache
from app.settings import Settings
from app.tenancy.context import tenant_bypass


async def grant_plan(
    db: AsyncSession,
    organization_id: str,
    plan_code: str,
    *,
    status: str = SUB_STATUS_ACTIVE,
    period_days: int | None = None,
    external_ref: str | None = None,
    provider: str = 'manual',
    now: int | None = None,
) -> Subscription:
    """Put ``organization_id`` on ``plan_code`` and record the change exactly once."""
    now = now_ms() if now is None else now
    if status not in {
        SUB_STATUS_ACTIVE, SUB_STATUS_TRIALING, SUB_STATUS_PAST_DUE,
        SUB_STATUS_SUSPENDED, SUB_STATUS_CANCELED,
    }:
        raise PlatformError('BILLING_STATUS_UNKNOWN', f'未知订阅状态 {status}')

    with tenant_bypass('billing.manual: operator grant across one tenant'):
        plan = await db.scalar(select(Plan).where(Plan.code == plan_code))
        if plan is None:
            raise PlatformError('BILLING_PLAN_UNKNOWN', f'套餐不存在 {plan_code}')
        organization = await db.get(Organization, organization_id)
        if organization is None:
            raise PlatformError('ORG_NOT_FOUND', '组织不存在', 404)

        subscription = await db.scalar(
            select(Subscription).where(
                Subscription.organization_id == organization_id,
            ),
        )
        days = period_days or 30
        period_end = now + max(days, 1) * 86400 * 1000
        if subscription is None:
            subscription = Subscription(
                organization_id=organization_id, plan_id=plan.id,
                status=status, current_period_start=now,
                current_period_end=period_end, seats=0,
            )
            db.add(subscription)
        subscription.plan_id = plan.id
        subscription.status = status
        subscription.current_period_start = now
        subscription.current_period_end = period_end
        subscription.trial_ends_at = period_end if status == SUB_STATUS_TRIALING else None
        subscription.cancel_at_period_end = False
        subscription.provider = provider
        if external_ref is not None:
            subscription.external_ref = external_ref
        subscription.update_time = now

        organization.plan_id = plan.id
        if status == SUB_STATUS_ACTIVE:
            organization.status = 'ACTIVE'
            organization.suspended_at = None
        elif status == SUB_STATUS_SUSPENDED:
            organization.status = 'SUSPENDED'
            organization.suspended_at = organization.suspended_at or now

        # Deterministic replay key: the same grant at the same instant is one event.
        event_key = f'manual:{organization_id}:{plan_code}:{status}:{now}'
        existing = await db.scalar(
            select(BillingEvent.id).where(
                BillingEvent.external_event_id == event_key,
            ),
        )
        if existing is None:
            db.add(BillingEvent(
                organization_id=organization_id,
                provider=provider,
                event_type=BILLING_EVENT_PLAN_CHANGED,
                external_event_id=event_key,
                payload_json=json.dumps({
                    'organizationId': organization_id,
                    'planCode': plan_code,
                    'status': status,
                    'periodStart': now,
                    'periodEnd': period_end,
                }, ensure_ascii=False),
                processed_at=now,
                create_time=now,
            ))
        await db.flush()
        invalidate_feature_cache(organization_id)
        return subscription


async def _cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(
        prog='python -m app.billing.manual',
        description='Grant an organization a billing plan without a payment provider.',
    )
    parser.add_argument('--organization', required=True)
    parser.add_argument('--plan-code', required=True)
    parser.add_argument('--status', default=SUB_STATUS_ACTIVE)
    parser.add_argument('--period-days', type=int)
    parser.add_argument('--external-ref')
    parser.add_argument('--provider', default='manual')
    args = parser.parse_args(argv)

    settings = Settings()
    from app.db import Database

    database = Database(settings)
    try:
        async with database.sessions.begin() as db:
            subscription = await grant_plan(
                db, args.organization, args.plan_code,
                status=args.status, period_days=args.period_days,
                external_ref=args.external_ref, provider=args.provider,
            )
            return {
                'organizationId': subscription.organization_id,
                'planId': subscription.plan_id,
                'status': subscription.status,
                'currentPeriodStart': subscription.current_period_start,
                'currentPeriodEnd': subscription.current_period_end,
            }
    finally:
        await database.close()


def main(argv: list[str] | None = None) -> None:
    print(json.dumps(asyncio.run(_cli(argv)), ensure_ascii=False))


if __name__ == '__main__':
    main()