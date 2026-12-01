from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base


class Agent(Identity, Audit, Base):
    __tablename__ = 'aigc_agent'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    agent_name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None] = mapped_column(String(500))
    avatar: Mapped[str | None] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default='DRAFT')
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE', index=True)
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
        UniqueConstraint('key_hash', name='uq_aigc_agent_api_key_key_hash'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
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
    __table_args__ = (UniqueConstraint('agent_id', 'revision_no'),)

    id: Mapped[str] = mapped_column(
        String(50), primary_key=True, default=lambda: uuid4().hex,
    )
    agent_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    definition: Mapped[str] = mapped_column(Text)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
