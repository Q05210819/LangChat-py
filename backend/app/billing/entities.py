"""Billing ORM models (SaaS Waves 3-A and 4-A).

Nine tables in three scopes:

Global catalogue (shared by every tenant):
* ``plans``            — a priced tier. ``features_json`` keys mirror
  :data:`app.features.resolver.DEFAULT_FEATURES`.
* ``plan_quotas``      — the machine-readable limit per ``(plan, metric)``. Enforcement
  reads *only* this table; the ``plans.included_*`` columns are UI mirrors.

Tenant records (row-level isolated by ``organization_id``):
* ``subscriptions``    — exactly one row per organization, pointing at a plan and its
  current billing period.
* ``usage_counters``   — aggregated consumption for one ``(organization, metric,
  window_start)``; the hot row updated by every metered write.
* ``usage_events``     — append-only ledger keyed by a unique ``idempotency_key``; the
  source of truth for reconciliation against ``usage_counters``.
* ``billing_events``   — inbound webhook and lifecycle transitions, deduplicated by a
  unique ``external_event_id`` so a replayed delivery applies at most once.
* ``invoices``         — one local invoice per ``(organization, period_start)``; the
  provider's copy is reconciled against the metered amount.
* ``payments``         — provider payment records linked to an invoice (audit trail for
  ``invoice.paid`` / ``payment.failed``).

Platform state:
* ``billing_scheduler_state`` — one row per periodic task; the conditional update makes
  exactly one process run a tick when several share the database.

Enumerated strings (billing period, subscription status, window kind, overage policy,
event type) are kept as plain ``String`` columns with Python constants instead of a
database enum, so adding a value never requires a migration that rewrites the type.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Identity, now_ms
from app.db import Base

# --- Enum-like string constants ------------------------------------------------

BILLING_PERIODS: tuple[str, ...] = ('MONTHLY', 'YEARLY')

SUB_STATUS_TRIALING = 'TRIALING'
SUB_STATUS_ACTIVE = 'ACTIVE'
SUB_STATUS_PAST_DUE = 'PAST_DUE'
SUB_STATUS_SUSPENDED = 'SUSPENDED'
SUB_STATUS_CANCELED = 'CANCELED'
SUB_STATUS_INCOMPLETE = 'INCOMPLETE'
SUB_STATUSES: tuple[str, ...] = (
    SUB_STATUS_TRIALING,
    SUB_STATUS_ACTIVE,
    SUB_STATUS_PAST_DUE,
    SUB_STATUS_SUSPENDED,
    SUB_STATUS_CANCELED,
    SUB_STATUS_INCOMPLETE,
)

OVERAGE_HARD_BLOCK = 'HARD_BLOCK'
OVERAGE_METERED = 'METERED'
OVERAGE_POLICIES: tuple[str, ...] = (OVERAGE_HARD_BLOCK, OVERAGE_METERED)

# Window kinds. RUN is one billing run/conversation; TOTAL never resets.
WINDOW_RUN = 'RUN'
WINDOW_DAY = 'DAY'
WINDOW_MONTH = 'MONTH'
WINDOW_TOTAL = 'TOTAL'
WINDOW_KINDS: tuple[str, ...] = (WINDOW_RUN, WINDOW_DAY, WINDOW_MONTH, WINDOW_TOTAL)

# Metric names shared by plan_quotas, usage_counters and usage_events.
METRIC_RUN = 'run'
METRIC_TOKEN = 'token'
METRIC_MODEL_CALL = 'model_call'
METRIC_STORAGE_BYTE = 'storage_byte'
METRIC_VECTOR_BYTE = 'vector_byte'
METRIC_KNOWLEDGE_BASE = 'knowledge_base'
METRIC_SEAT = 'seat'
METRIC_RUN_CONCURRENCY = 'run_concurrency'
METRIC_JOB_CONCURRENCY = 'job_concurrency'

# Billing sources recorded on a usage event.
SOURCE_RUNTIME = 'RUNTIME'
SOURCE_WORKFLOW = 'WORKFLOW'
SOURCE_ANALYSIS = 'ANALYSIS'
SOURCE_MEMORY_EMBED = 'MEMORY_EMBED'
SOURCE_KNOWLEDGE_EMBED = 'KNOWLEDGE_EMBED'
SOURCE_KNOWLEDGE_RERANK = 'KNOWLEDGE_RERANK'
SOURCE_MEDIA_IMAGE = 'MEDIA_IMAGE'
SOURCE_MEDIA_OCR = 'MEDIA_OCR'
SOURCE_MEDIA_VIDEO = 'MEDIA_VIDEO'
SOURCE_FILE = 'FILE'
SOURCE_KNOWLEDGE = 'KNOWLEDGE'

# Billing event types. Both inbound provider webhooks and local lifecycle transitions
# land in ``billing_events``; the type is a string, never a database enum.
BILLING_EVENT_PLAN_CHANGED = 'plan.changed'
BILLING_EVENT_SUBSCRIPTION_UPDATED = 'subscription.updated'
BILLING_EVENT_INVOICE_PAID = 'invoice.paid'
BILLING_EVENT_PAYMENT_FAILED = 'payment.failed'
BILLING_EVENT_LIFECYCLE = 'lifecycle.transition'
BILLING_EVENT_TYPES: tuple[str, ...] = (
    BILLING_EVENT_PLAN_CHANGED,
    BILLING_EVENT_SUBSCRIPTION_UPDATED,
    BILLING_EVENT_INVOICE_PAID,
    BILLING_EVENT_PAYMENT_FAILED,
    BILLING_EVENT_LIFECYCLE,
)

# Invoice/payment records are local mirrors of the provider's objects.
INVOICE_STATUS_OPEN = 'OPEN'
INVOICE_STATUS_PAID = 'PAID'
INVOICE_STATUS_VOID = 'VOID'
INVOICE_STATUSES: tuple[str, ...] = (
    INVOICE_STATUS_OPEN, INVOICE_STATUS_PAID, INVOICE_STATUS_VOID,
)

PAYMENT_STATUS_SUCCEEDED = 'SUCCEEDED'
PAYMENT_STATUS_FAILED = 'FAILED'
PAYMENT_STATUSES: tuple[str, ...] = (
    PAYMENT_STATUS_SUCCEEDED, PAYMENT_STATUS_FAILED,
)

# The one periodic task driven by the lifecycle scheduler.
BILLING_TASK_LIFECYCLE = 'billing.lifecycle'


class Plan(Identity, Base):
    """A global priced tier. ``code`` is the stable public handle."""

    __tablename__ = 'plans'

    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    price: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    currency: Mapped[str] = mapped_column(String(8), default='CNY')
    billing_period: Mapped[str] = mapped_column(String(20), default='MONTHLY')
    # UI mirrors of the quota rows below; enforcement never reads these.
    included_seats: Mapped[int] = mapped_column(Integer, default=0)
    included_tokens: Mapped[int] = mapped_column(BigInteger, default=0)
    included_cost: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    included_storage_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    included_vector_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    included_knowledge_bases: Mapped[int] = mapped_column(Integer, default=0)
    # 0 means no per-organization request-rate limit.
    rate_limit_rpm: Mapped[int] = mapped_column(Integer, default=0)
    features_json: Mapped[str] = mapped_column(Text, default='{}')
    overage_policy: Mapped[str] = mapped_column(String(20), default='HARD_BLOCK')
    is_public: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_no: Mapped[int] = mapped_column(Integer, default=0)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    update_time: Mapped[int] = mapped_column(
        BigInteger, default=now_ms, onupdate=now_ms,
    )


class PlanQuota(Identity, Base):
    """One machine-enforced limit for a plan and metric.

    A missing row means "unlimited". A negative ``limit_value`` means unlimited too;
    both exist so the seed can express LEGACY seats explicitly if it ever needs to.
    """

    __tablename__ = 'plan_quotas'
    __table_args__ = (
        UniqueConstraint('plan_id', 'metric', name='uq_plan_quotas_plan_id_metric'),
    )

    plan_id: Mapped[str] = mapped_column(
        ForeignKey('plans.id', ondelete='CASCADE'), index=True,
    )
    metric: Mapped[str] = mapped_column(String(40))
    limit_value: Mapped[int] = mapped_column(BigInteger)
    window_kind: Mapped[str] = mapped_column(String(20))
    overage_policy: Mapped[str] = mapped_column(String(20))


class Subscription(Identity, Base):
    """One subscription per organization; the source of the active plan."""

    __tablename__ = 'subscriptions'
    __table_args__ = (
        Index('ix_subscriptions_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('organization_id', name='uq_subscriptions_organization_id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    plan_id: Mapped[str] = mapped_column(ForeignKey('plans.id'))
    status: Mapped[str] = mapped_column(String(20), default='TRIALING', index=True)
    current_period_start: Mapped[int] = mapped_column(BigInteger)
    current_period_end: Mapped[int] = mapped_column(BigInteger)
    trial_ends_at: Mapped[int | None] = mapped_column(BigInteger)
    seats: Mapped[int] = mapped_column(Integer, default=0)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    external_ref: Mapped[str | None] = mapped_column(String(200), unique=True)
    provider: Mapped[str | None] = mapped_column(String(40))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    update_time: Mapped[int] = mapped_column(
        BigInteger, default=now_ms, onupdate=now_ms,
    )


class UsageCounter(Identity, Base):
    """Aggregated usage for one ``(organization, metric, window_start)`` bucket."""

    __tablename__ = 'usage_counters'
    __table_args__ = (
        UniqueConstraint(
            'organization_id', 'metric', 'window_start',
            name='uq_usage_counters_org_metric_window',
        ),
        Index('ix_usage_counters_organization_id_metric', 'organization_id', 'metric'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    metric: Mapped[str] = mapped_column(String(40))
    window_start: Mapped[int] = mapped_column(BigInteger)
    window_end: Mapped[int] = mapped_column(BigInteger)
    used: Mapped[int] = mapped_column(BigInteger, default=0)
    cost_used: Mapped[float] = mapped_column(Numeric(18, 6), default=0)


class UsageEvent(Identity, Base):
    """Append-only usage ledger row. ``idempotency_key`` makes a replay a no-op."""

    __tablename__ = 'usage_events'
    __table_args__ = (
        Index(
            'ix_usage_events_organization_id_metric_create_time',
            'organization_id', 'metric', 'create_time',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    metric: Mapped[str] = mapped_column(String(40))
    # Negative quantities are legitimate: storage/knowledge revocations are metered.
    quantity: Mapped[int] = mapped_column(BigInteger)
    amount: Mapped[float | None] = mapped_column(Numeric(18, 6))
    # No FK to aigc_run: workflow/analysis/media/embed events may not have a run.
    run_id: Mapped[str | None] = mapped_column(String(50))
    resource_type: Mapped[str | None] = mapped_column(String(40))
    resource_id: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(40))
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)

class BillingEvent(Identity, Base):
    """One inbound webhook or local lifecycle transition.

    ``external_event_id`` is the idempotency boundary: the provider's event id for a
    webhook, or a deterministic ``lifecycle:{org}:{from}->{to}:{period}`` string for a
    scheduler transition. A replayed delivery inserts nothing and performs no action.
    """

    __tablename__ = 'billing_events'
    __table_args__ = (
        UniqueConstraint(
            'external_event_id', name='uq_billing_events_external_event_id',
        ),
        Index(
            'ix_billing_events_organization_id_event_type',
            'organization_id', 'event_type',
        ),
        Index('ix_billing_events_external_event_id', 'external_event_id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    provider: Mapped[str] = mapped_column(String(40))
    event_type: Mapped[str] = mapped_column(String(60))
    external_event_id: Mapped[str] = mapped_column(String(200))
    payload_json: Mapped[str] = mapped_column(Text, default='{}')
    processed_at: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Invoice(Identity, Base):
    """A local invoice for one organization billing period."""

    __tablename__ = 'invoices'
    __table_args__ = (
        UniqueConstraint(
            'organization_id', 'period_start', name='uq_invoices_org_period_start',
        ),
        UniqueConstraint('external_ref', name='uq_invoices_external_ref'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    period_start: Mapped[int] = mapped_column(BigInteger)
    period_end: Mapped[int] = mapped_column(BigInteger)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    currency: Mapped[str] = mapped_column(String(8), default='CNY')
    status: Mapped[str] = mapped_column(String(20), default=INVOICE_STATUS_OPEN)
    provider: Mapped[str | None] = mapped_column(String(40))
    external_ref: Mapped[str | None] = mapped_column(String(200))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    update_time: Mapped[int] = mapped_column(
        BigInteger, default=now_ms, onupdate=now_ms,
    )


class Payment(Identity, Base):
    """One provider payment attempt recorded against an invoice."""

    __tablename__ = 'payments'
    __table_args__ = (
        Index('ix_payments_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('external_ref', name='uq_payments_external_ref'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    invoice_id: Mapped[str | None] = mapped_column(
        ForeignKey('invoices.id', ondelete='CASCADE'), index=True,
    )
    amount: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    currency: Mapped[str] = mapped_column(String(8), default='CNY')
    status: Mapped[str] = mapped_column(String(20), default=PAYMENT_STATUS_SUCCEEDED)
    provider: Mapped[str | None] = mapped_column(String(40))
    external_ref: Mapped[str | None] = mapped_column(String(200))
    paid_at: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class BillingSchedulerState(Base):
    """Durable watermark for a periodic billing task.

    The scheduler advances it with a conditional
    ``UPDATE ... WHERE last_run_ms <= now - interval``; ``rowcount == 1`` means this
    process owns the tick, so concurrent replicas cannot double-process an organization.
    The task name is the primary key: one row per periodic task, no surrogate id.
    """

    __tablename__ = 'billing_scheduler_state'

    task: Mapped[str] = mapped_column(String(50), primary_key=True)
    last_run_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    update_time: Mapped[int] = mapped_column(
        BigInteger, default=now_ms, onupdate=now_ms,
    )
