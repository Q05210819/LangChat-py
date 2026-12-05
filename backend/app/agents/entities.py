from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base

APP_TYPES = ('CHAT', 'WORKFLOW', 'AGENTIC')


class Agent(Identity, Audit, Base):
    __tablename__ = 'aigc_agent'
    __table_args__ = (
        Index('ix_aigc_agent_organization_id_id', 'organization_id', 'id'),
        CheckConstraint(
            "app_type IN ('CHAT', 'WORKFLOW', 'AGENTIC')",
            name='aigc_agent_app_type_check',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    agent_name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(String(500))
    avatar: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default='DRAFT')
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE', index=True)
    # Query projection of the current revision's appType. The source of truth for any given
    # run/publish remains ``AgentRevision.definition['appType']``; editing it appends a
    # revision and updates this projection, never rewrites history.
    app_type: Mapped[str] = mapped_column(
        String(20), default='CHAT', server_default='CHAT',
    )
    workflow_revision_id: Mapped[str | None] = mapped_column(String(50))
    system_prompt: Mapped[str] = mapped_column(Text, default='')
    reasoning_model_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_model.id', ondelete='SET NULL'),
    )
    knowledge_ids: Mapped[str] = mapped_column(Text, default='[]')
    skill_ids: Mapped[str] = mapped_column(Text, default='[]')
    mcp_ids: Mapped[str] = mapped_column(Text, default='[]')
    model_config_json: Mapped[str] = mapped_column(Text, default='')
    welcome_message: Mapped[str | None] = mapped_column(Text)
    default_suggestions: Mapped[str | None] = mapped_column(Text)
    enable_auto_suggestion: Mapped[bool] = mapped_column(Boolean, default=False)
    tags: Mapped[str | None] = mapped_column(Text)
    meta_json: Mapped[str | None] = mapped_column(Text)


class AgentApiKey(Identity, Audit, Base):
    """A bearer credential bound to exactly one agent.

    Only a SHA-256 hash is stored for lookup; the original value is encrypted through the
    shared ``credentials`` table and can be read back by its creator alone.
    """

    __tablename__ = 'aigc_agent_api_key'
    __table_args__ = (
        Index('ix_aigc_agent_api_key_organization_id_id', 'organization_id', 'id'),
        UniqueConstraint('key_hash', name='uq_aigc_agent_api_key_key_hash'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    agent_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str] = mapped_column(String(100), default='')
    remark: Mapped[str | None] = mapped_column(String(500))
    key_hash: Mapped[str] = mapped_column(String(64))
    key_hint: Mapped[str] = mapped_column(String(64), default='')
    credential_id: Mapped[str | None] = mapped_column(
        ForeignKey('credentials.id', ondelete='SET NULL'), index=True,
    )
    status: Mapped[str] = mapped_column(String(20), default='ENABLED', index=True)


class AgentRevision(Base):
    """Immutable configuration snapshot. Never update a row; append a new revision."""

    __tablename__ = 'aigc_agent_revision'
    __table_args__ = (
        UniqueConstraint('agent_id', 'revision_no'),
        Index(
            'ix_aigc_agent_revision_organization_id_agent_id',
            'organization_id', 'agent_id',
        ),
    )

    id: Mapped[str] = mapped_column(
        String(50), primary_key=True, default=lambda: uuid4().hex,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    agent_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    definition: Mapped[str] = mapped_column(Text)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
