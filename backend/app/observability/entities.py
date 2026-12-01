"""Per-call observability records. Billing snapshots are added in T12."""

from sqlalchemy import BigInteger, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Identity, now_ms
from app.db import Base


class ModelCall(Identity, Base):
    __tablename__ = 'aigc_model_call'

    run_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='CASCADE'), index=True,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default='COMPLETED')
    error_code: Mapped[str | None] = mapped_column(String(100))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
