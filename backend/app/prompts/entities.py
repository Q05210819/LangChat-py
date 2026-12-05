"""Reusable prompt templates and their immutable revisions.

A template is an owner-scoped resource (PRIVATE/ORG visibility, DRAFT/ENABLED/PUBLISHED/
DISABLED status). Each edit appends a new revision; ``current_revision_id`` is a read
projection of the newest revision. Revisions are never updated so a published Agent
revision keeps the exact prompt content it froze at creation time.
"""

from uuid import uuid4

from sqlalchemy import BigInteger, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.auth.policy import register_resource
from app.db import Base


class PromptTemplate(Identity, Audit, Base):
    __tablename__ = 'aigc_prompt_template'
    __table_args__ = (
        Index('ix_aigc_prompt_template_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(100))
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE', index=True)
    status: Mapped[str] = mapped_column(String(20), default='DRAFT')
    current_revision_id: Mapped[str | None] = mapped_column(String(50))


class PromptTemplateRevision(Base):
    """Append-only snapshot of a template. Never update; add a new revision instead."""

    __tablename__ = 'aigc_prompt_template_revision'
    __table_args__ = (
        UniqueConstraint('template_id', 'revision_no'),
        Index(
            'ix_aigc_prompt_template_revision_organization_id_template_id',
            'organization_id', 'template_id',
        ),
    )

    id: Mapped[str] = mapped_column(
        String(50), primary_key=True, default=lambda: uuid4().hex,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    template_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_prompt_template.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    content: Mapped[str] = mapped_column(Text, default='')
    variables_json: Mapped[str] = mapped_column(Text, default='[]')
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


register_resource('prompt', PromptTemplate)
