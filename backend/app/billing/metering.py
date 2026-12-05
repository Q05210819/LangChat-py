"""The single metering egress (SaaS Wave 3-B).

Every provider call in the system funnels through :class:`MeteringService`, which writes
the append-only ``usage_events`` ledger and folds the same quantity into
``usage_counters`` using :func:`app.billing.entitlements.apply_usage` — the one ledger
writer. No other module writes usage rows.

Call sites describe *what happened* in a :class:`MeteringContext` rather than threading a
run/organization through every adapter: runtime, workflows, analysis, memory embedding
and knowledge indexing each open a context with :func:`metering_context`, and the
instrumented adapters (:mod:`app.billing.adapters`) read it back with
:func:`current_metering`.

Failure policy
--------------
A metering write runs in its own short transaction (or the caller's, when one is passed)
and is retried once. A metering outage must not lose the request's primary result, but it
also must not silently disappear: a second failure raises ``METERING_FAILED`` (500).
``HARD_BLOCK`` quotas are checked *before* the write, and the write still happens when
the check trips, so the overage is visible before the 402/upgrade prompt is returned.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import NamedTuple

from app.api.errors import PlatformError
from app.billing import entitlements
from app.billing.entities import (
    METRIC_MODEL_CALL,
    METRIC_TOKEN,
    OVERAGE_HARD_BLOCK,
    SOURCE_RUNTIME,
)
from app.models.types import Usage
from app.observability.usage import call_amount

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MeteringContext:
    """What a metered call is attributed to. ``organization_id`` is mandatory.

    ``db`` is an optional caller session. When present, the instrumented adapters write
    usage in *that* transaction instead of opening a second connection: a provider call
    made while a SQLite session already holds a read/write lock would otherwise hit a
    ``database is locked`` error from the independent writer.
    """

    organization_id: str
    run_id: str | None = None
    principal_id: str = ''
    source: str = SOURCE_RUNTIME
    scene: str = ''
    db: object | None = None


_context: ContextVar[MeteringContext | None] = ContextVar(
    'billing_metering_context', default=None,
)


def current_metering() -> MeteringContext | None:
    """Return the metering context of the current task, if any."""
    return _context.get()


@contextmanager
def metering_context(
    *,
    organization_id: str,
    run_id: str | None = None,
    principal_id: str = '',
    source: str = SOURCE_RUNTIME,
    scene: str = '',
    db=None,
):
    """Attribute provider usage recorded inside the block to this run/organization."""
    token = _context.set(MeteringContext(
        organization_id=organization_id,
        run_id=run_id,
        principal_id=principal_id,
        source=source,
        scene=scene,
        db=db,
    ))
    try:
        yield
    finally:
        _context.reset(token)


@contextmanager
def bind_session(db, *, organization_id: str | None = None):
    """Reuse ``db`` for metering writes made inside the block.

    Clones the active metering context (keeping its organization/run/source) but adds the
    caller's session, so an instrumented adapter that runs while a transaction is open
    writes into the same transaction rather than opening a second writer. Falls back to a
    fresh context keyed on ``organization_id`` when no context is active.
    """
    ctx = current_metering()
    if ctx is not None:
        cloned = replace(ctx, db=db)
    else:
        cloned = MeteringContext(organization_id=organization_id or '', db=db)
    token = _context.set(cloned)
    try:
        yield
    finally:
        _context.reset(token)


class UsageSample(NamedTuple):
    metric: str
    quantity: int
    amount: Decimal | None
    idempotency_key: str
    resource_type: str | None
    resource_id: str | None


class MeteringService:
    """Process-wide writer configured once from the application lifespan."""

    def __init__(self, settings, database) -> None:
        self.settings = settings
        self.database = database

    # -- public API ----------------------------------------------------------

    async def record(
        self,
        *,
        metric: str,
        quantity: int = 1,
        organization_id: str | None = None,
        source: str | None = None,
        amount: Decimal | None = None,
        run_id: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        idempotency_key: str | None = None,
        db=None,
        context: MeteringContext | None = None,
        enforce: bool = True,
    ) -> bool:
        """Record one usage event. Returns False when it was a duplicate/no-op."""
        ctx = context or current_metering()
        org = organization_id or (ctx.organization_id if ctx else None)
        if not org:
            return False
        if db is None and ctx is not None:
            db = ctx.db
        return await self.record_many(
            [UsageSample(
                metric=metric,
                quantity=int(quantity),
                amount=amount,
                idempotency_key=idempotency_key or f'{metric}:{uuid.uuid4().hex}',
                resource_type=resource_type,
                resource_id=resource_id,
            )],
            organization_id=org,
            source=source or (ctx.source if ctx else SOURCE_RUNTIME),
            run_id=run_id if run_id is not None else (ctx.run_id if ctx else None),
            db=db,
            enforce=enforce,
        )

    async def record_call(
        self,
        *,
        usage: Usage | None = None,
        organization_id: str | None = None,
        source: str | None = None,
        run_id: str | None = None,
        billing_type: str | None = None,
        input_price: Decimal | None = None,
        output_price: Decimal | None = None,
        times_price: Decimal | None = None,
        resource_type: str = 'model',
        resource_id: str | None = None,
        idempotency_key: str | None = None,
        db=None,
        context: MeteringContext | None = None,
        enforce: bool = True,
    ) -> bool:
        """Record one provider call as ``model_call`` plus (when known) ``token``.

        The two events share a key prefix and the same transaction, so a crash cannot
        leave a call counted but its tokens missing. The token amount is priced from the
        prices snapshotted on the model row at admission time.
        """
        ctx = context or current_metering()
        org = organization_id or (ctx.organization_id if ctx else None)
        if not org:
            return False
        if db is None and ctx is not None:
            db = ctx.db
        base = idempotency_key or uuid.uuid4().hex
        amount = call_amount(
            billing_type=billing_type,
            input_price=input_price,
            output_price=output_price,
            times_price=times_price,
            usage=usage,
        )
        samples = [UsageSample(
            metric=METRIC_MODEL_CALL,
            quantity=1,
            amount=None,
            idempotency_key=f'model:{base}:call',
            resource_type=resource_type,
            resource_id=resource_id,
        )]
        tokens = usage.total_tokens if usage is not None else None
        if tokens:
            samples.append(UsageSample(
                metric=METRIC_TOKEN,
                quantity=int(tokens),
                amount=amount,
                idempotency_key=f'model:{base}:token',
                resource_type=resource_type,
                resource_id=resource_id,
            ))
        return await self.record_many(
            samples,
            organization_id=org,
            source=source or (ctx.source if ctx else SOURCE_RUNTIME),
            run_id=run_id if run_id is not None else (ctx.run_id if ctx else None),
            db=db,
            enforce=enforce,
        )

    async def record_many(
        self,
        samples: Sequence[UsageSample],
        *,
        organization_id: str,
        source: str,
        run_id: str | None = None,
        db=None,
        enforce: bool = True,
    ) -> bool:
        """Write several events atomically, checking HARD_BLOCK quotas first."""
        if not samples:
            return False

        async def _write(session):
            violation: PlatformError | None = None
            plan = await entitlements.resolve_plan(session, organization_id)
            if enforce:
                for sample in samples:
                    quota = await entitlements.get_quota(session, plan, sample.metric)
                    if (
                        quota is None
                        or quota.overage_policy != OVERAGE_HARD_BLOCK
                        or quota.limit_value < 0
                    ):
                        continue
                    try:
                        await entitlements.check_available(
                            session, organization_id, sample.metric,
                            sample.quantity, plan=plan,
                        )
                    except PlatformError as exc:
                        violation = exc
                        break
            wrote = False
            for sample in samples:
                wrote = await entitlements.apply_usage(
                    session,
                    organization_id=organization_id,
                    metric=sample.metric,
                    quantity=sample.quantity,
                    idempotency_key=sample.idempotency_key,
                    source=source,
                    amount=sample.amount,
                    run_id=run_id,
                    resource_type=sample.resource_type,
                    resource_id=sample.resource_id,
                ) or wrote
            return wrote, violation

        if db is not None:
            wrote, violation = await _write(db)
        else:
            wrote, violation = await self._independent(_write)
        if violation is not None:
            # Record first, then refuse: the overage is visible to the billing page.
            raise violation
        return wrote

    async def _independent(self, operation):
        """Run ``operation`` in a short transaction, retrying once on failure."""
        last: Exception | None = None
        for attempt in range(2):
            try:
                async with self.database.sessions.begin() as session:
                    return await operation(session)
            except PlatformError:
                raise
            except Exception as exc:  # noqa: BLE001 - retried, then surfaced
                last = exc
                logger.warning(
                    'metering write failed (attempt %d/2)', attempt + 1, exc_info=True,
                )
        raise PlatformError(
            'METERING_FAILED', '用量计量暂时不可用，请稍后重试', 500,
        ) from last


# --- Process singleton --------------------------------------------------------

_service: MeteringService | None = None


def configure_metering(settings, database) -> MeteringService:
    """Install the process-wide service. Called once from the app lifespan."""
    global _service
    _service = MeteringService(settings, database)
    return _service


def current_service() -> MeteringService | None:
    return _service


def reset_metering() -> None:
    """Test hook: forget the configured service."""
    global _service
    _service = None


async def record(**kwargs) -> bool:
    service = _service
    if service is None:
        return False
    return await service.record(**kwargs)


async def record_call(**kwargs) -> bool:
    service = _service
    if service is None:
        return False
    return await service.record_call(**kwargs)


__all__ = [
    'MeteringContext',
    'MeteringService',
    'UsageSample',
    'bind_session',
    'configure_metering',
    'current_metering',
    'current_service',
    'metering_context',
    'record',
    'record_call',
    'reset_metering',
]