"""Workspace and workspace-file storage.

A workspace belongs to one conversation and carries the same owner/department
authorization as the conversation. Files are *logical* paths that point at an existing
``aigc_oss`` object; the object key or server path is never exposed to clients. The file
row is a child of the workspace and inherits its organization/owner/department scope rather
than repeating those columns.
"""

from sqlalchemy import BigInteger, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base

WORKSPACE_STATUSES = frozenset({'ACTIVE', 'ARCHIVED'})
FILE_KINDS = frozenset({'INPUT', 'ARTIFACT'})


class Workspace(Identity, Audit, Base):
    __tablename__ = 'aigc_workspace'
    __table_args__ = (
        Index('ix_aigc_workspace_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint(
            'conversation_id', 'name',
            name='aigc_workspace_conversation_id_name_key',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_conversation.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str] = mapped_column(String(255), default='默认工作空间')
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE', index=True)


class WorkspaceFile(Identity, Base):
    __tablename__ = 'aigc_workspace_file'
    __table_args__ = (
        UniqueConstraint(
            'workspace_id', 'path',
            name='aigc_workspace_file_workspace_id_path_key',
        ),
        Index(
            'ix_aigc_workspace_file_organization_id_workspace_id',
            'organization_id', 'workspace_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    workspace_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_workspace.id', ondelete='CASCADE'), index=True,
    )
    oss_id: Mapped[str] = mapped_column(ForeignKey('aigc_oss.id'), index=True)
    path: Mapped[str] = mapped_column(String(1024))
    name: Mapped[str] = mapped_column(String(255))
    media_type: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    kind: Mapped[str] = mapped_column(String(20), default='INPUT')
    run_id: Mapped[str | None] = mapped_column(String(50), index=True)
    created_by: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
