"""A2A peer entity: card metadata snapshot plus an allowed-skill allowlist."""

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.auth.policy import register_resource
from app.db import Base


class A2APeer(Identity, Audit, Base):
    __tablename__ = 'aigc_a2a_peer'
    __table_args__ = (
        Index('ix_aigc_a2a_peer_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    card_url: Mapped[str] = mapped_column(String(2000))
    card_hash: Mapped[str] = mapped_column(String(64), default='')
    protocol_version: Mapped[str] = mapped_column(String(20), default='1.0')
    interface_url: Mapped[str] = mapped_column(String(2000))
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'),
    )
    allowed_skills_json: Mapped[str] = mapped_column(Text, default='[]')
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=30)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE')


register_resource('a2a_peer', A2APeer)
