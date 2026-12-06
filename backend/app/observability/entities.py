"""Per-call observability records and the immutable billing snapshot for each call."""

from decimal import Decimal

from sqlalchemy import BigInteger, ForeignKey, Index, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Identity, now_ms
from app.db import Base


class ModelCall(Identity, Base):
    __tablename__ = 'aigc_model_call'
    __table_args__ = (
        Index('ix_aigc_model_call_organization_id_id', 'organization_id', 'id'),
        # CD-07: supports the observability overview's ``create_time >= :first`` range filter
        # and ``ORDER BY create_time DESC, id DESC``; the composite ``(organization_id, id)``
        # prefix above cannot serve the filtered column. The overview loads the whole window
        # (no LIMIT) and aggregates in Python, so PostgreSQL may still choose a parallel seq
        # scan for wide fetches; the index mainly serves ordered/narrow-slice access.
        Index('ix_aigc_model_call_create_time', 'create_time'),
    )

    run_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='CASCADE'), index=True,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    # Dimensions are snapshotted so reports stay truthful after a model is renamed or
    # removed. ``model`` keeps the upstream wire name; ``model_name`` is the catalog name.
    model_id: Mapped[str | None] = mapped_column(String(50), index=True)
    model_name: Mapped[str | None] = mapped_column(String(100))
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    call_type: Mapped[str] = mapped_column(String(20), default='CHAT')
    scene: Mapped[str] = mapped_column(String(50), default='AGENT_CHAT')
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default='SUCCESS')
    error_code: Mapped[str | None] = mapped_column(String(100))
    # Prices and the computed amount are the values in force when the call happened;
    # later model price edits must not rewrite history. ``amount`` stays NULL when usage
    # or pricing is unknown — unknown consumption is never recorded as zero.
    billing_type: Mapped[str | None] = mapped_column(String(20))
    input_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))
    output_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))
    times_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(16, 6))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
