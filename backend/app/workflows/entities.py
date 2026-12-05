"""Workflow definitions and their immutable revisions.

A workflow is an owner-scoped resource whose executable content lives on append-only
revisions. ``current_revision_id`` is a read projection of the newest revision; a run pins
``workflow_revision_id`` so publishing a newer revision never mutates history.

Templates follow the same shape: the template row is mutable metadata, revisions are
immutable JSON DAG snapshots that must pass the same validator.
"""

from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.auth.policy import register_resource
from app.db import Base

WORKFLOW_VISIBILITIES = ('PRIVATE', 'ORG')
WORKFLOW_STATUSES = ('DRAFT', 'PUBLISHED', 'DISABLED')


class Workflow(Identity, Audit, Base):
    __tablename__ = 'aigc_workflow'
    __table_args__ = (
        Index('ix_aigc_workflow_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default='DRAFT')
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE', index=True)
    current_revision_id: Mapped[str | None] = mapped_column(String(50))


class WorkflowRevision(Base):
    """Append-only DAG snapshot. Never update; add a new revision instead."""

    __tablename__ = 'aigc_workflow_revision'
    __table_args__ = (
        UniqueConstraint('workflow_id', 'revision_no'),
        Index(
            'ix_aigc_workflow_revision_organization_id_workflow_id',
            'organization_id', 'workflow_id',
        ),
    )

    id: Mapped[str] = mapped_column(
        String(50), primary_key=True, default=lambda: uuid4().hex,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    workflow_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_workflow.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    definition_json: Mapped[str] = mapped_column(Text)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class WorkflowTemplate(Identity, Audit, Base):
    __tablename__ = 'aigc_workflow_template'
    __table_args__ = (
        Index('ix_aigc_workflow_template_organization_id_id', 'organization_id', 'id'),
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


class WorkflowTemplateRevision(Base):
    """Append-only template snapshot; validated with the same workflow validator."""

    __tablename__ = 'aigc_workflow_template_revision'
    __table_args__ = (
        UniqueConstraint('template_id', 'revision_no'),
        Index(
            'ix_aigc_workflow_template_revision_organization_id_template_id',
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
        ForeignKey('aigc_workflow_template.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    definition_json: Mapped[str] = mapped_column(Text)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


register_resource('workflow', Workflow)
register_resource('workflow_template', WorkflowTemplate)
