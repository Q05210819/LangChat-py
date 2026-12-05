from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.auth.policy import register_resource
from app.db import Base


class Skill(Identity, Audit, Base):
    """A skill package. ``current_version_id`` points at an immutable snapshot."""

    __tablename__ = 'aigc_skill'
    __table_args__ = (
        Index('ix_aigc_skill_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    name: Mapped[str] = mapped_column(String(100))
    title: Mapped[str | None] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(String(50))
    entry_file: Mapped[str] = mapped_column(String(255), default='SKILL.md')
    license: Mapped[str | None] = mapped_column(String(100))
    tags: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE')
    current_version_id: Mapped[str | None] = mapped_column(String(50))
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    package_size: Mapped[int] = mapped_column(BigInteger, default=0)
    oss_filename: Mapped[str | None] = mapped_column(String(500))
    source: Mapped[str] = mapped_column(String(20), default='ZIP')


class SkillVersion(Identity, Audit, Base):
    """One immutable workspace snapshot; edits append a new version row."""

    __tablename__ = 'aigc_skill_version'
    __table_args__ = (
        UniqueConstraint('skill_id', 'version_no'),
        Index(
            'ix_aigc_skill_version_organization_id_skill_id',
            'organization_id', 'skill_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    skill_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_skill.id', ondelete='CASCADE'), index=True,
    )
    version_no: Mapped[int] = mapped_column(Integer)
    workspace_path: Mapped[str] = mapped_column(String(1000))
    entry_file: Mapped[str] = mapped_column(String(255), default='SKILL.md')
    metadata_json: Mapped[str] = mapped_column(Text, default='{}')
    # Versioned tool-action definitions (name/description/inputSchema/toolRef/
    # approvalRequired). Old rows read as ``[]``; a new version snapshots the list.
    actions_json: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(20), default='ZIP')
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    package_size: Mapped[int] = mapped_column(BigInteger, default=0)


register_resource('skill', Skill)
