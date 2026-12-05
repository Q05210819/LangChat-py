"""Tenant lifecycle, deletion ledger, checkpoint mapping and per-tenant metrics.

These tables are deliberately isolated from ``app.auth.entities.Organization``:

* ``aigc_tenant_lifecycle_event`` and ``aigc_tenant_deletion`` have **no** foreign key to
  ``organizations`` so the audit ledger survives a hard delete of the organization.
* ``aigc_tenant_deletion_step`` only references its parent deletion row.
* ``aigc_checkpoint_thread`` and ``aigc_tenant_metric`` are ordinary tenant tables and do
  cascade with the organization.

The lifecycle column added on ``organizations`` (``lifecycle_state``) is the authoritative
gate; ``status``/``suspended_at`` remain billing-only (Wave 4 semantics).
"""

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Identity, now_ms
from app.db import Base

LIFECYCLE_ACTIVE = 'ACTIVE'
LIFECYCLE_DEACTIVATED = 'DEACTIVATED'
LIFECYCLE_PENDING_DELETION = 'PENDING_DELETION'
LIFECYCLE_DELETED = 'DELETED'

LIFECYCLE_STATES = (
    LIFECYCLE_ACTIVE,
    LIFECYCLE_DEACTIVATED,
    LIFECYCLE_PENDING_DELETION,
    LIFECYCLE_DELETED,
)

DELETION_REQUESTED = 'REQUESTED'
DELETION_SCHEDULED = 'SCHEDULED'
DELETION_RUNNING = 'RUNNING'
DELETION_FAILED = 'FAILED'
DELETION_COMPLETED = 'COMPLETED'
DELETION_CANCELED = 'CANCELED'

DELETION_STATUSES = (
    DELETION_REQUESTED,
    DELETION_SCHEDULED,
    DELETION_RUNNING,
    DELETION_FAILED,
    DELETION_COMPLETED,
    DELETION_CANCELED,
)

DELETION_MODES = ('SOFT_DELETE', 'HARD_DELETE', 'ERASURE')

STEP_PENDING = 'PENDING'
STEP_RUNNING = 'RUNNING'
STEP_DONE = 'DONE'
STEP_FAILED = 'FAILED'
STEP_SKIPPED = 'SKIPPED'

STEP_STATUSES = (STEP_PENDING, STEP_RUNNING, STEP_DONE, STEP_FAILED, STEP_SKIPPED)


class TenantLifecycleEvent(Identity, Base):
    """Append-only lifecycle audit. No organization FK on purpose (kept after purge)."""

    __tablename__ = 'aigc_tenant_lifecycle_event'
    __table_args__ = (
        UniqueConstraint('organization_id', 'idempotency_key',
                         name='aigc_tenant_lifecycle_event_org_idem_key'),
        Index('ix_aigc_tenant_lifecycle_event_organization_id_create_time',
              'organization_id', 'create_time'),
        Index('ix_aigc_tenant_lifecycle_event_org_action_time',
              'organization_id', 'action', 'create_time'),
    )

    organization_id: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(40))
    actor_account_id: Mapped[str | None] = mapped_column(String(50))
    request_id: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str] = mapped_column(Text, default='{}', server_default='{}')
    idempotency_key: Mapped[str | None] = mapped_column(String(120))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class TenantDeletion(Identity, Base):
    """Deletion request ledger. No organization FK on purpose (kept after purge)."""

    __tablename__ = 'aigc_tenant_deletion'
    __table_args__ = (
        UniqueConstraint('idempotency_key', name='aigc_tenant_deletion_idempotency_key_key'),
        Index('ix_aigc_tenant_deletion_organization_id_status',
              'organization_id', 'status'),
        Index('ix_aigc_tenant_deletion_status_scheduled_for', 'status', 'scheduled_for'),
    )

    organization_id: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default=DELETION_REQUESTED,
                                        server_default=DELETION_REQUESTED)
    mode: Mapped[str] = mapped_column(String(20))
    requested_by_account_id: Mapped[str | None] = mapped_column(String(50))
    requested_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    scheduled_for: Mapped[int] = mapped_column(BigInteger)
    started_at: Mapped[int | None] = mapped_column(BigInteger)
    completed_at: Mapped[int | None] = mapped_column(BigInteger)
    last_error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default='0')
    idempotency_key: Mapped[str] = mapped_column(String(120))


class TenantDeletionStep(Identity, Base):
    """Per-step progress for one deletion, so a purge job is resumable and idempotent."""

    __tablename__ = 'aigc_tenant_deletion_step'
    __table_args__ = (
        UniqueConstraint('deletion_id', 'step_key',
                         name='aigc_tenant_deletion_step_deletion_id_step_key_key'),
        Index('ix_aigc_tenant_deletion_step_organization_id_step_key',
              'organization_id', 'step_key'),
        Index('ix_aigc_tenant_deletion_step_deletion_id_status',
              'deletion_id', 'status'),
    )

    organization_id: Mapped[str] = mapped_column(String(50))
    deletion_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_tenant_deletion.id', ondelete='CASCADE'),
    )
    step_key: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20), default=STEP_PENDING,
                                        server_default=STEP_PENDING)
    attempt: Mapped[int] = mapped_column(Integer, default=0, server_default='0')
    last_error: Mapped[str | None] = mapped_column(Text)
    detail_json: Mapped[str] = mapped_column(Text, default='{}', server_default='{}')
    started_at: Mapped[int | None] = mapped_column(BigInteger)
    completed_at: Mapped[int | None] = mapped_column(BigInteger)


class CheckpointThread(Identity, Base):
    """App-owned organization <-> LangGraph thread mapping.

    ``run_id`` intentionally has no FK so the mapping outlives the run row and can still
    be used to purge saver tables. ``thread_id`` is globally unique by LangGraph design.
    """

    __tablename__ = 'aigc_checkpoint_thread'
    __table_args__ = (
        UniqueConstraint('thread_id', name='aigc_checkpoint_thread_thread_id_key'),
        Index('ix_aigc_checkpoint_thread_organization_id_created_at',
              'organization_id', 'created_at'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    thread_id: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[str | None] = mapped_column(String(50))
    scope: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    erased_at: Mapped[int | None] = mapped_column(BigInteger)


class TenantMetric(Identity, Base):
    """Per-organization aggregate metric. ``organization_id`` is the partition key."""

    __tablename__ = 'aigc_tenant_metric'
    __table_args__ = (
        UniqueConstraint('organization_id', 'metric', 'window_kind', 'window_start',
                         'dimension_key',
                         name='aigc_tenant_metric_org_metric_window_dim_key'),
        Index('ix_aigc_tenant_metric_organization_id_metric_window_start',
              'organization_id', 'metric', 'window_start'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    metric: Mapped[str] = mapped_column(String(60))
    window_kind: Mapped[str] = mapped_column(String(10))
    window_start: Mapped[int] = mapped_column(BigInteger)
    dimension_key: Mapped[str] = mapped_column(String(120), default='', server_default='')
    value: Mapped[int] = mapped_column(BigInteger, default=0, server_default='0')
    update_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)