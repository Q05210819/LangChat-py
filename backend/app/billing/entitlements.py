"""Plan entitlements: resolve, gate, check and account usage (SaaS Wave 3-C).

This module owns the **only** writer for the usage ledger (:func:`apply_usage`) and the
counter it increments. :mod:`app.billing.metering` and the admission reservations in this
module both go through it, so the ``usage_events`` sum and the ``usage_counters.used``
value can never drift apart.

Unit conventions
----------------
Every quantity on a usage event is expressed in the metric's own natural unit:

=============== ================================================================
metric          unit for one ``quantity`` point
=============== ================================================================
``run``         one admitted run = 1
``token``       one model token (prompt + completion)
``model_call``  one provider request/response pair = 1
``storage_byte``one byte of file storage (negative on revoke)
``vector_byte`` one byte of vector index storage (negative on delete)
``knowledge_base`` one knowledge base = 1 (negative on delete)
``seat``        one member seat = 1
``run_concurrency`` one concurrent run slot = 1
``job_concurrency`` one concurrent job slot = 1
=============== ================================================================

A ``plan_quotas`` row whose ``window_kind`` is ``MONTH`` resets its counter at the first
of the month, ``DAY`` at midnight UTC, ``TOTAL`` never, and ``RUN`` is per-run accounting
(its counter window is the run itself; callers pass ``window_start`` when needed).
A missing quota row means *unlimited*.

Enforcement policy is taken from the quota row: ``HARD_BLOCK`` refuses the operation
that would cross the limit, ``METERED`` lets it through and only records it.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.billing.entities import (
    OVERAGE_HARD_BLOCK,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_CANCELED,
    SUB_STATUS_INCOMPLETE,
    SUB_STATUS_PAST_DUE,
    SUB_STATUS_SUSPENDED,
    SUB_STATUS_TRIALING,
    WINDOW_DAY,
    WINDOW_MONTH,
    WINDOW_RUN,
    WINDOW_TOTAL,
    Plan,
    PlanQuota,
    Subscription,
    UsageCounter,
    UsageEvent,
)

# Statuses that may use the plan. PAST_DUE is a grace period: keep working, keep
# recording, and let the billing page (Wave 4) prompt for payment. SUSPENDED is
# deliberately absent: reads stay available, but spending is refused by ``status_gate``.
USABLE_STATUSES = (SUB_STATUS_TRIALING, SUB_STATUS_ACTIVE, SUB_STATUS_PAST_DUE)
# ``resolve_plan`` derives the plan for every status that still *has* one — including
# SUSPENDED, so a suspended tenant sees its real plan (and its real quota) rather than a
# spendable FREE fallback. Only canceled/incomplete fall back to FREE.
_SUBSCRIBED_STATUSES = USABLE_STATUSES + (SUB_STATUS_SUSPENDED,)

_METRIC_LABELS = {
    'run': '运行次数',
    'token': 'Token 用量',
    'model_call': '模型调用',
    'storage_byte': '存储空间',
    'vector_byte': '向量存储',
    'knowledge_base': '知识库数量',
    'seat': '席位',
    'run_concurrency': '并发运行',
    'job_concurrency': '并发任务',
}

# Metrics whose quota counts live objects rather than ledger events. ``check_available``
# is given an explicit ``used_override`` for these; the counter is not authoritative.
_DERIVED_METRICS = frozenset({'seat', 'run_concurrency', 'job_concurrency'})

_UNLIMITED_WINDOW = (0, 2**62)


def metric_label(metric: str) -> str:
    return _METRIC_LABELS.get(metric, metric)


# --- Windows -----------------------------------------------------------------


def window_bounds(window_kind: str, now: int) -> tuple[int, int]:
    """Return the ``[start, end)`` millisecond bounds of ``window_kind`` at ``now``.

    ``TOTAL`` returns a very large fixed range so the counter row never resets. ``RUN``
    callers pass the run's own window; this function treats it like ``TOTAL`` because a
    run must not be split by the calendar.
    """
    if window_kind in (WINDOW_TOTAL, WINDOW_RUN):
        return _UNLIMITED_WINDOW
    moment = datetime.fromtimestamp(now / 1000, UTC)
    if window_kind == WINDOW_DAY:
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif window_kind == WINDOW_MONTH:
        start = moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if start.month == 12:
            end = start.replace(year=start.year + 1, month=1)
        else:
            end = start.replace(month=start.month + 1)
    else:
        raise PlatformError('QUOTA_WINDOW_UNKNOWN', f'未知配额窗口 {window_kind}', 400)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


# --- Resolution --------------------------------------------------------------


async def resolve_subscription(db, organization_id: str) -> Subscription | None:
    return await db.scalar(
        select(Subscription).where(Subscription.organization_id == organization_id)
    )


async def resolve_plan(
    db, organization_id: str, *, subscription: Subscription | None = None,
) -> Plan | None:
    """Return the plan in force for ``organization_id``.

    A usable subscription wins. A canceled/incomplete subscription falls back to the
    FREE plan. When no FREE plan row exists (unit-test databases built with
    ``metadata.create_all`` and no seed) the organization is **unlimited** and ``None``
    is returned, which every caller treats as "no enforcement".
    """
    if subscription is None:
        subscription = await resolve_subscription(db, organization_id)
    if subscription is not None and subscription.status in _SUBSCRIBED_STATUSES:
        plan = await db.get(Plan, subscription.plan_id)
        if plan is not None:
            return plan
    return await db.scalar(select(Plan).where(Plan.code == 'FREE'))


async def plan_quotas(db, plan: Plan) -> dict[str, PlanQuota]:
    rows = await db.scalars(select(PlanQuota).where(PlanQuota.plan_id == plan.id))
    return {row.metric: row for row in rows}


async def get_quota(db, plan: Plan | None, metric: str) -> PlanQuota | None:
    if plan is None:
        return None
    return await db.scalar(select(PlanQuota).where(
        PlanQuota.plan_id == plan.id, PlanQuota.metric == metric,
    ))


async def plan_features(db, organization_id: str) -> dict | None:
    """Return the plan's feature map, or ``None`` when the org is unlimited."""
    plan = await resolve_plan(db, organization_id)
    if plan is None:
        return None
    try:
        data = json.loads(plan.features_json or '{}')
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


async def rate_limit_rpm(db, organization_id: str) -> int:
    """Per-organization request rate; ``0`` means unlimited."""
    plan = await resolve_plan(db, organization_id)
    return int(plan.rate_limit_rpm or 0) if plan is not None else 0


async def enforce_rate_limit(
    db, rate_limiter, organization_id: str, *, enabled: bool, now: int | None = None,
) -> None:
    """Apply the plan's per-organization requests-per-minute limit.

    The window is the UTC minute, so instances behind a load balancer share one
    counter. ``enabled=False`` (the deployment switch) and a ``0`` plan rate both
    pass through: unlimited deployments behave exactly as before billing existed.
    """
    if not enabled:
        return
    rpm = await rate_limit_rpm(db, organization_id)
    if rpm <= 0:
        return
    moment = now_ms() if now is None else now
    window = moment // 60_000
    if not await rate_limiter.hit(
        f'org:{organization_id}:rpm:{window}', rpm, 60, enabled=True,
    ):
        raise PlatformError(
            'QUOTA_EXCEEDED', '组织请求频率已达套餐上限，请稍后再试', 429,
        )


# --- Status gate -------------------------------------------------------------


async def status_gate(db, organization_id: str) -> Subscription | None:
    """Reject a subscription that may not consume the plan.

    No subscription (or no plan catalogue at all) is allowed: that is how a freshly
    created test database and a pre-billing deployment behave. A row in ``CANCELED`` or
    ``INCOMPLETE`` or ``SUSPENDED`` state is refused with ``SUBSCRIPTION_INACTIVE`` so a
    tenant cannot keep using a plan it stopped paying for. ``SUSPENDED`` may still read
    its own billing/subscription data — this gate is only placed on spend entry points.
    """
    subscription = await resolve_subscription(db, organization_id)
    if subscription is None:
        return None
    if subscription.status in (
        SUB_STATUS_CANCELED, SUB_STATUS_INCOMPLETE, SUB_STATUS_SUSPENDED,
    ):
        raise PlatformError(
            'SUBSCRIPTION_INACTIVE', '订阅已停用，请联系管理员续费', 402,
        )
    return subscription


ensure_status = status_gate


# --- Counter reads -----------------------------------------------------------


async def counter_used(
    db, organization_id: str, metric: str, window_start: int,
) -> int:
    used = await db.scalar(select(UsageCounter.used).where(
        UsageCounter.organization_id == organization_id,
        UsageCounter.metric == metric,
        UsageCounter.window_start == window_start,
    ))
    return int(used or 0)


async def current_used(
    db, organization_id: str, metric: str, quota: PlanQuota, *, now: int | None = None,
) -> int:
    now = now_ms() if now is None else now
    start, _ = window_bounds(quota.window_kind, now)
    return await counter_used(db, organization_id, metric, start)


# --- Admission check ---------------------------------------------------------


async def check_available(
    db,
    organization_id: str,
    metric: str,
    quantity: int = 0,
    *,
    used_override: int | None = None,
    plan: Plan | None = None,
    now: int | None = None,
) -> None:
    """Raise ``QUOTA_EXCEEDED`` (402) if ``quantity`` more would cross a HARD limit.

    ``METERED`` quotas never block. ``used_override`` supplies the live count for
    derived metrics (seats, concurrency) that are not written to the ledger. When no
    plan/quota exists the call is a no-op, keeping unlimited deployments and
    plan-less test databases functional.
    """
    plan = await resolve_plan(db, organization_id) if plan is None else plan
    quota = await get_quota(db, plan, metric)
    if quota is None or quota.overage_policy != OVERAGE_HARD_BLOCK:
        return
    if quota.limit_value < 0:
        return
    if used_override is not None:
        used = int(used_override)
    else:
        used = await current_used(db, organization_id, metric, quota, now=now)
    if used + int(quantity) > int(quota.limit_value):
        raise PlatformError(
            'QUOTA_EXCEEDED',
            f'{metric_label(metric)}已达套餐上限（{int(quota.limit_value)}）',
            402,
        )


# --- The one ledger writer ---------------------------------------------------


async def _bump_counter(
    db, *, organization_id: str, metric: str, window_start: int, window_end: int,
    quantity: int, amount: Decimal | None,
) -> None:
    delta_cost = Decimal(str(amount)) if amount is not None else Decimal('0')
    result = await db.execute(
        update(UsageCounter)
        .where(
            UsageCounter.organization_id == organization_id,
            UsageCounter.metric == metric,
            UsageCounter.window_start == window_start,
        )
        .values(
            used=UsageCounter.used + quantity,
            cost_used=UsageCounter.cost_used + delta_cost,
        )
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) > 0:
        return
    try:
        async with db.begin_nested():
            db.add(UsageCounter(
                organization_id=organization_id,
                metric=metric,
                window_start=window_start,
                window_end=window_end,
                used=quantity,
                cost_used=delta_cost,
            ))
            await db.flush()
    except IntegrityError:
        # Another writer created the bucket first; fold our delta into it.
        await db.execute(
            update(UsageCounter)
            .where(
                UsageCounter.organization_id == organization_id,
                UsageCounter.metric == metric,
                UsageCounter.window_start == window_start,
            )
            .values(
                used=UsageCounter.used + quantity,
                cost_used=UsageCounter.cost_used + delta_cost,
            )
            .execution_options(synchronize_session=False)
        )


async def apply_usage(
    db,
    *,
    organization_id: str,
    metric: str,
    quantity: int,
    idempotency_key: str,
    source: str,
    amount: Decimal | None = None,
    run_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    window_kind: str | None = None,
    now: int | None = None,
) -> bool:
    """Append one ledger event and fold it into the counter atomically.

    Returns ``False`` when ``idempotency_key`` was already recorded (a replay is a
    no-op), ``True`` when the event was written. Both the event and the counter update
    happen in the caller's transaction, so a rolled-back request never leaks usage.
    """
    now = now_ms() if now is None else now
    if idempotency_key:
        exists = await db.scalar(
            select(UsageEvent.id).where(UsageEvent.idempotency_key == idempotency_key)
        )
        if exists is not None:
            return False
    if window_kind is None:
        plan = await resolve_plan(db, organization_id)
        quota = await get_quota(db, plan, metric)
        window_kind = quota.window_kind if quota is not None else WINDOW_TOTAL
    start, end = window_bounds(window_kind, now)
    try:
        async with db.begin_nested():
            db.add(UsageEvent(
                organization_id=organization_id,
                metric=metric,
                quantity=int(quantity),
                amount=Decimal(str(amount)) if amount is not None else None,
                run_id=run_id,
                resource_type=resource_type,
                resource_id=resource_id,
                source=source,
                idempotency_key=idempotency_key,
                create_time=now,
            ))
            await db.flush()
    except IntegrityError:
        # A concurrent replay inserted the same key first; do not double count.
        return False
    await _bump_counter(
        db, organization_id=organization_id, metric=metric,
        window_start=start, window_end=end,
        quantity=int(quantity), amount=amount,
    )
    return True


# --- Reservations (thin wrappers over the one writer) ------------------------


async def reserve(
    db,
    *,
    organization_id: str,
    metric: str,
    quantity: int,
    idempotency_key: str,
    source: str,
    amount: Decimal | None = None,
    run_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
) -> bool:
    """Hold ``quantity`` against a plan quota before work starts.

    No plan or no quota row means unlimited: the reservation is skipped rather than
    writing a meaningless ledger event. A HARD_BLOCK quota is checked first; METERED is
    recorded only. Returns whether a row was written.
    """
    plan = await resolve_plan(db, organization_id)
    quota = await get_quota(db, plan, metric)
    if quota is None:
        return False
    if quota.overage_policy == OVERAGE_HARD_BLOCK:
        await check_available(
            db, organization_id, metric, quantity, plan=plan,
        )
    return await apply_usage(
        db, organization_id=organization_id, metric=metric, quantity=quantity,
        idempotency_key=idempotency_key, source=source, amount=amount,
        run_id=run_id, resource_type=resource_type, resource_id=resource_id,
        window_kind=quota.window_kind,
    )


async def release(
    db,
    *,
    organization_id: str,
    metric: str,
    quantity: int,
    reserved_key: str,
    idempotency_key: str,
    source: str,
    run_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
) -> bool:
    """Reverse a :func:`reserve` that was written.

    Skipped when the matching reservation event never happened, so release can be
    called unconditionally at finalize without creating negative usage.
    """
    held = await db.scalar(
        select(UsageEvent.id).where(UsageEvent.idempotency_key == reserved_key)
    )
    if held is None:
        return False
    return await apply_usage(
        db, organization_id=organization_id, metric=metric, quantity=-int(quantity),
        idempotency_key=idempotency_key, source=source,
        run_id=run_id, resource_type=resource_type, resource_id=resource_id,
    )


__all__ = [
    'USABLE_STATUSES',
    'apply_usage',
    'check_available',
    'counter_used',
    'current_used',
    'enforce_rate_limit',
    'ensure_status',
    'get_quota',
    'metric_label',
    'plan_features',
    'plan_quotas',
    'rate_limit_rpm',
    'release',
    'reserve',
    'resolve_plan',
    'resolve_subscription',
    'status_gate',
    'window_bounds',
]