"""Business records for conversations, messages, runs and their event log.

``aigc_run_event`` stores the already-adapted OpenAI chunk (the same document the SSE
adapter emitted) so the original message-log panel can replay a run without knowing any
internal runtime type. The partial unique index on ``aigc_run`` is the cross-process
conversation lock: at most one QUEUED/RUNNING run may exist per conversation.
"""

from sqlalchemy import (
    BigInteger,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity, now_ms
from app.db import Base

ACTIVE_RUN_STATUSES = ('QUEUED', 'RUNNING')


class Conversation(Identity, Audit, Base):
    __tablename__ = 'aigc_conversation'
    __table_args__ = (
        Index('ix_aigc_conversation_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    agent_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    title: Mapped[str] = mapped_column(String(255), default='新会话')
    share_id: Mapped[str | None] = mapped_column(String(50), index=True)
    # Set only for conversations opened through an external API key. Such a conversation
    # belongs to the key, never to the user who created the key.
    api_key_id: Mapped[str | None] = mapped_column(String(50), index=True)


class Message(Identity, Base):
    __tablename__ = 'aigc_message'
    __table_args__ = (
        Index('ix_aigc_message_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_conversation.id', ondelete='CASCADE'), index=True,
    )
    agent_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    chat_id: Mapped[str | None] = mapped_column(String(50), index=True)
    # Monotonic per conversation; create_time alone cannot order a turn whose user and
    # assistant messages are written within the same millisecond.
    seq: Mapped[int] = mapped_column(Integer, default=0)
    role: Mapped[str] = mapped_column(String(20))
    message: Mapped[str] = mapped_column(Text, default='')
    type: Mapped[str] = mapped_column(String(20), default='text')
    model: Mapped[str | None] = mapped_column(String(200))
    input_token: Mapped[int | None] = mapped_column(Integer)
    output_token: Mapped[int | None] = mapped_column(Integer)
    duration: Mapped[int | None] = mapped_column(BigInteger)
    finish_reason: Mapped[str | None] = mapped_column(String(50))
    likes: Mapped[int] = mapped_column(Integer, default=0)
    trace_info: Mapped[str | None] = mapped_column(Text)
    attachments: Mapped[str | None] = mapped_column(Text)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Run(Identity, Base):
    __tablename__ = 'aigc_run'
    __table_args__ = (
        Index('ix_aigc_run_organization_id_id', 'organization_id', 'id'),

        Index(
            'uq_aigc_run_active_conversation', 'conversation_id', unique=True,
            sqlite_where=text("status IN ('QUEUED', 'RUNNING')"),
            postgresql_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    principal_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    # Nullable for durable workflow runs: a workflow is not necessarily wrapped in an
    # Agent. Chat runs still always set both columns.
    agent_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_agent.id', ondelete='CASCADE'), index=True,
    )
    agent_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_agent_revision.id', ondelete='CASCADE'), index=True,
    )
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_conversation.id', ondelete='CASCADE'), index=True,
    )
    # M2 durable workflow columns. All are nullable so historical chat runs remain valid.
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    workflow_revision_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_workflow_revision.id', ondelete='SET NULL'), index=True,
    )
    parent_run_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='SET NULL'), index=True,
    )
    checkpoint_thread_id: Mapped[str | None] = mapped_column(String(100))
    resume_state: Mapped[str | None] = mapped_column(Text)
    # Denormalized for per-key metering; the principal stays the key's creating user so
    # message/run foreign keys remain valid.
    api_key_id: Mapped[str | None] = mapped_column(String(50), index=True)
    status: Mapped[str] = mapped_column(String(20), default='QUEUED', index=True)
    model: Mapped[str | None] = mapped_column(String(200))
    error_code: Mapped[str | None] = mapped_column(String(100))
    error_message: Mapped[str | None] = mapped_column(Text)
    deadline_at: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[int | None] = mapped_column(BigInteger)
    finished_at: Mapped[int | None] = mapped_column(BigInteger)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    update_time: Mapped[int] = mapped_column(BigInteger, default=now_ms, onupdate=now_ms)


class RunCheckpointRef(Base):
    """Points at the last committed LangGraph checkpoint for a durable run.

    The PostgresSaver owns the checkpoint bytes; this table only records which checkpoint a
    run may resume from and which namespace/schema it was written with. A missing row means
    the run has no resumable state and the resume endpoint must refuse rather than rebuild.
    """

    __tablename__ = 'aigc_run_checkpoint_ref'
    __table_args__ = (
        Index('ix_aigc_run_checkpoint_ref_organization_id_run_id', 'organization_id', 'run_id'),
        # ``run_id`` is the primary key, so a plain tenant index is enough for scans.
        Index('ix_aigc_run_checkpoint_ref_organization_id', 'organization_id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    run_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='CASCADE'), primary_key=True,
    )
    checkpoint_id: Mapped[str] = mapped_column(String(100))
    namespace: Mapped[str] = mapped_column(String(200), default='')
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class RunEventRow(Identity, Base):
    __tablename__ = 'aigc_run_event'
    __table_args__ = (
        Index('ix_aigc_run_event_organization_id_id', 'organization_id', 'id'),
        UniqueConstraint('run_id', 'seq', name='aigc_run_event_run_id_seq_key'),)

    run_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_run.id', ondelete='CASCADE'), index=True,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    principal_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    agent_id: Mapped[str | None] = mapped_column(String(50), index=True)
    conversation_id: Mapped[str | None] = mapped_column(String(50), index=True)
    chat_id: Mapped[str | None] = mapped_column(String(50), index=True)
    message_id: Mapped[str | None] = mapped_column(String(50))
    seq: Mapped[int] = mapped_column(Integer)
    type: Mapped[str] = mapped_column(String(50))
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    payload: Mapped[str] = mapped_column(Text)
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
