from sqlalchemy import ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class KnowledgeBase(Identity, Audit, Base):
    """Minimal knowledge scope used by agent binding checks; T6 extends this module."""

    __tablename__ = 'aigc_knowledge'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE')
    status: Mapped[int] = mapped_column(Integer, default=1)
