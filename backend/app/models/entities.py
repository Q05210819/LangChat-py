from decimal import Decimal

from sqlalchemy import Double, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class Model(Identity, Audit, Base):
    """Organization model catalog; credentials live encrypted in ``credentials``."""

    __tablename__ = 'aigc_model'
    __table_args__ = (
        Index('ix_aigc_model_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str] = mapped_column(String(100))
    type: Mapped[str] = mapped_column(String(20))
    provider: Mapped[str] = mapped_column(String(50))
    model: Mapped[str] = mapped_column(String(200))
    max_token: Mapped[int | None] = mapped_column(Integer)
    temperature: Mapped[float | None] = mapped_column(Double)
    top_p: Mapped[float | None] = mapped_column(Double)
    timeout: Mapped[int | None] = mapped_column(Integer)
    base_url: Mapped[str | None] = mapped_column(String(500))
    endpoint: Mapped[str | None] = mapped_column(String(500))
    config_json: Mapped[str] = mapped_column(Text, default='{}')
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    billing_type: Mapped[str] = mapped_column(String(20), default='TOKEN')
    input_price: Mapped[Decimal] = mapped_column(Numeric(10, 6), default=Decimal('0'))
    output_price: Mapped[Decimal] = mapped_column(Numeric(10, 6), default=Decimal('0'))
    times_price: Mapped[Decimal] = mapped_column(Numeric(10, 6), default=Decimal('0'))
    context_window: Mapped[int | None] = mapped_column(Integer)
