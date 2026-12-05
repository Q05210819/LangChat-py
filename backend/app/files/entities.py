from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base


class StoredFile(Identity, Audit, Base):
    """Uploaded bytes owned by one user. The object key is always server-generated."""

    __tablename__ = 'aigc_oss'
    __table_args__ = (
        Index('ix_aigc_oss_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    purpose: Mapped[str] = mapped_column(String(100))
    object_key: Mapped[str] = mapped_column(String(255), unique=True)
    original_filename: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    ext: Mapped[str] = mapped_column(String(20), default='')
    platform: Mapped[str] = mapped_column(String(20), default='LOCAL')
    resource_kind: Mapped[str | None] = mapped_column(String(50))
    resource_id: Mapped[str | None] = mapped_column(String(50))
    revoked_at: Mapped[int | None] = mapped_column(BigInteger, index=True)

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None


__all__ = ['StoredFile', 'now_ms']
