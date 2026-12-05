from sqlalchemy import BigInteger, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base

JOB_STATUSES = frozenset({'queued', 'running', 'succeeded', 'failed'})


class Job(Identity, Audit, Base):
    """A unit of recoverable work.

    Delivery is at-least-once: a worker must hold the current ``attempt_token`` to extend
    its lease or write a result. ``reconcile`` requeues jobs whose lease expired, up to
    ``max_attempts``; stale workers can never commit after a newer attempt started.
    """

    __tablename__ = 'aigc_job'
    __table_args__ = (
        Index('ix_aigc_job_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    kind: Mapped[str] = mapped_column(String(50), index=True)
    status: Mapped[str] = mapped_column(String(20), default='queued', index=True)
    payload: Mapped[str] = mapped_column(Text, default='{}')
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    attempt_token: Mapped[str | None] = mapped_column(String(50))
    worker_id: Mapped[str | None] = mapped_column(String(100))
    lease_expires_at: Mapped[int | None] = mapped_column(BigInteger)
    available_at: Mapped[int] = mapped_column(BigInteger, default=now_ms, index=True)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(Text)
