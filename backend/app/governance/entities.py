"""Governance storage (M5 WS8).

Nine tables, all keyed to an organization (department optional), that hold the M5
governance surface:

* ``aigc_model_route`` — explicit scene/capability routing with an ordered fallback list.
* ``aigc_quota`` — token/cost limit per subject (principal or org) over a time window.
* ``aigc_quota_reservation`` — atomic pre-call reservation, settled against real usage.
  ``(run_id, quota_id)`` is unique so reserve/settle are idempotent.
* ``aigc_cost_alert`` / ``aigc_cost_alert_event`` — threshold config and fired events,
  deduplicated by ``idempotency_key`` (alert+window).
* ``aigc_notification`` — in-app notifications for alert recipients.
* ``aigc_content_policy`` — per-scope content thresholds/actions.
* ``aigc_content_check`` — one row per evaluated category; flagged rows hold temporarily
  encrypted ciphertext until a reviewer decides.
* ``aigc_security_event`` — append-only audit trail (redacted metadata only).

These are administrator-managed configuration/records, not owner-scoped resources, so
they are not registered with the generic resource predicate; every query is org-scoped in
SQL and gated by an explicit permission check.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base


class ModelRoute(Identity, Audit, Base):
    __tablename__ = 'aigc_model_route'
    __table_args__ = (
        Index('ix_aigc_model_route_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    scene: Mapped[str] = mapped_column(String(100))
    capability: Mapped[str] = mapped_column(String(50))
    primary_model_id: Mapped[str] = mapped_column(String(50))
    fallback_model_ids_json: Mapped[str] = mapped_column(Text, default='[]')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class Quota(Identity, Audit, Base):
    __tablename__ = 'aigc_quota'
    __table_args__ = (
        Index('ix_aigc_quota_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    subject_type: Mapped[str] = mapped_column(String(20))
    subject_id: Mapped[str] = mapped_column(String(50), index=True)
    window_kind: Mapped[str] = mapped_column(String(20))
    window_start: Mapped[int | None] = mapped_column(BigInteger)
    token_limit: Mapped[int | None] = mapped_column(Integer)
    cost_limit: Mapped[float | None] = mapped_column(Numeric(16, 6))
    action: Mapped[str] = mapped_column(String(20))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class QuotaReservation(Identity, Base):
    __tablename__ = 'aigc_quota_reservation'
    __table_args__ = (
        UniqueConstraint(
            'run_id', 'quota_id', name='uq_aigc_quota_reservation_run_quota',
        ),
        Index(
            'ix_aigc_quota_reservation_organization_id_quota_id',
            'organization_id', 'quota_id',
        ),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    quota_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_quota.id', ondelete='CASCADE'), index=True,
    )
    run_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='CASCADE'), index=True,
    )
    idempotency_key: Mapped[str] = mapped_column(String(200), index=True)
    reserved_tokens: Mapped[int | None] = mapped_column(Integer)
    reserved_amount: Mapped[float | None] = mapped_column(Numeric(16, 6))
    actual_tokens: Mapped[int | None] = mapped_column(Integer)
    actual_amount: Mapped[float | None] = mapped_column(Numeric(16, 6))
    status: Mapped[str] = mapped_column(String(20), default='RESERVED', index=True)
    unknown_usage: Mapped[bool] = mapped_column(Boolean, default=False)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class CostAlert(Identity, Base):
    __tablename__ = 'aigc_cost_alert'
    __table_args__ = (
        Index('ix_aigc_cost_alert_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    metric: Mapped[str] = mapped_column(String(20))
    threshold: Mapped[float] = mapped_column(Numeric(16, 6))
    window_kind: Mapped[str] = mapped_column(String(20))
    recipient_user_ids_json: Mapped[str] = mapped_column(Text, default='[]')
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class CostAlertEvent(Identity, Base):
    __tablename__ = 'aigc_cost_alert_event'
    __table_args__ = (
        UniqueConstraint('idempotency_key', name='uq_aigc_cost_alert_event_idempotency'),
        Index(
            'ix_aigc_cost_alert_event_organization_id_alert_id',
            'organization_id', 'alert_id',
        ),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    alert_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_cost_alert.id', ondelete='CASCADE'), index=True,
    )
    window_key: Mapped[str] = mapped_column(String(50))
    observed_value: Mapped[float] = mapped_column(Numeric(16, 6))
    status: Mapped[str] = mapped_column(String(20))
    notification_id: Mapped[str | None] = mapped_column(String(50))
    idempotency_key: Mapped[str] = mapped_column(String(200))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Notification(Identity, Base):
    __tablename__ = 'aigc_notification'
    __table_args__ = (
        Index('ix_aigc_notification_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    recipient_user_id: Mapped[str] = mapped_column(
        ForeignKey('users.id'), index=True,
    )
    category: Mapped[str] = mapped_column(String(50))
    title: Mapped[str] = mapped_column(String(200))
    redacted_body: Mapped[str] = mapped_column(Text)
    resource_kind: Mapped[str | None] = mapped_column(String(50))
    resource_id: Mapped[str | None] = mapped_column(String(50))
    read_at: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    expires_at: Mapped[int | None] = mapped_column(BigInteger)


class ContentPolicy(Identity, Audit, Base):
    __tablename__ = 'aigc_content_policy'
    __table_args__ = (
        Index('ix_aigc_content_policy_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    scope: Mapped[str] = mapped_column(String(20))
    category: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(20))
    threshold: Mapped[float] = mapped_column(Double)
    calibration_id: Mapped[str | None] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)


class ContentCheck(Identity, Base):
    __tablename__ = 'aigc_content_check'
    __table_args__ = (
        Index('ix_aigc_content_check_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    run_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='SET NULL'), index=True,
    )
    message_id: Mapped[str | None] = mapped_column(String(50))
    policy_id: Mapped[str | None] = mapped_column(String(50), index=True)
    policy_version: Mapped[int | None] = mapped_column(Integer)
    direction: Mapped[str] = mapped_column(String(20))
    category: Mapped[str] = mapped_column(String(50), index=True)
    provider: Mapped[str] = mapped_column(String(50))
    raw_score: Mapped[float | None] = mapped_column(Double)
    calibrated_score: Mapped[float | None] = mapped_column(Double)
    action: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    redacted_excerpt: Mapped[str | None] = mapped_column(Text)
    payload_ciphertext: Mapped[str | None] = mapped_column(Text)
    payload_key_version: Mapped[str | None] = mapped_column(String(50))
    reviewed_by: Mapped[str | None] = mapped_column(String(50))
    reviewed_at: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class SecurityEvent(Identity, Base):
    __tablename__ = 'aigc_security_event'
    __table_args__ = (
        Index('ix_aigc_security_event_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    actor: Mapped[str | None] = mapped_column(String(50))
    resource_kind: Mapped[str | None] = mapped_column(String(50))
    resource_id: Mapped[str | None] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(100))
    decision: Mapped[str] = mapped_column(String(20))
    request_id: Mapped[str | None] = mapped_column(String(100), index=True)
    run_id: Mapped[str | None] = mapped_column(String(50), index=True)
    policy_version: Mapped[str | None] = mapped_column(String(100))
    metadata_json: Mapped[str] = mapped_column(Text, default='{}')
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
