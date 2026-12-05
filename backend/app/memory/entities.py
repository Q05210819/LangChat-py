"""ORM tables for long-term memory (migration 0017).

``aigc_memory`` rows are only retrievable once ``status == 'ACTIVE'``; the delete path writes
``TOMBSTONED`` first so retrieval stops immediately, and the cleanup job later purges the
content. ``aigc_memory_embedding`` is a dedicated namespace — it never reuses the knowledge
``aigc_segment_vector`` table or its index generations.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Double,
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

MEMORY_PRIVATE = 'PRIVATE'
MEMORY_ORG = 'ORG'
MEMORY_SCOPES = frozenset({MEMORY_PRIVATE, MEMORY_ORG})

MEMORY_KINDS = frozenset({'FACT', 'PREFERENCE', 'SUMMARY'})

MEMORY_PENDING = 'PENDING_CONFIRMATION'
MEMORY_ACTIVE = 'ACTIVE'
MEMORY_DISABLED = 'DISABLED'
MEMORY_TOMBSTONED = 'TOMBSTONED'
MEMORY_PURGED = 'PURGED'
MEMORY_STATUSES = frozenset({
    MEMORY_PENDING, MEMORY_ACTIVE, MEMORY_DISABLED, MEMORY_TOMBSTONED, MEMORY_PURGED,
})


class Memory(Identity, Audit, Base):
    """One confirmed (or candidate) long-term memory fragment.

    ``scope`` is not a general visibility column: PRIVATE is always owner-only, and ORG is
    only reachable by other users when the administrator policy in
    ``Settings.memory_org_sharing_enabled`` is on. ORG rows must carry a department.
    """

    __tablename__ = 'aigc_memory'
    __table_args__ = (
        Index('ix_aigc_memory_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
    scope: Mapped[str] = mapped_column(String(20), default=MEMORY_PRIVATE, index=True)
    kind: Mapped[str] = mapped_column(String(20), default='FACT', index=True)
    content: Mapped[str] = mapped_column(Text)
    source_message_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_message.id', ondelete='SET NULL'), index=True,
    )
    confidence: Mapped[float] = mapped_column(Double, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default=MEMORY_PENDING, index=True)
    expires_at: Mapped[int | None] = mapped_column(BigInteger, index=True)
    metadata_json: Mapped[str] = mapped_column(Text, default='{}')


class MemoryEmbedding(Identity, Audit, Base):
    """Vector for a confirmed memory, in an independent ``memory`` namespace.

    ``organization_id`` is duplicated here so filtering never has to join ``aigc_memory``;
    the unique key is per memory+model so re-embedding replaces the previous vector.
    """

    __tablename__ = 'aigc_memory_embedding'

    memory_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_memory.id', ondelete='CASCADE'), index=True,
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    namespace: Mapped[str] = mapped_column(String(80), default='memory')
    model_fingerprint: Mapped[str] = mapped_column(String(200))
    dimension: Mapped[int] = mapped_column(Integer)
    embedding: Mapped[str] = mapped_column(Text)
    index_status: Mapped[str] = mapped_column(String(20), default='pending', index=True)

    __table_args__ = (
        Index('ix_aigc_memory_embedding_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('memory_id', 'model_fingerprint'),
    )


class ConversationSummary(Identity, Audit, Base):
    """Rolling summary of a conversation range; never deletes the source messages.

    ``source_seq_start``/``source_seq_end`` are the inclusive message ``seq`` boundaries the
    summary covers, so the prompt can keep the same boundary as the original turns.
    """

    __tablename__ = 'aigc_conversation_summary'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_conversation.id', ondelete='CASCADE'), index=True,
    )
    source_seq_start: Mapped[int] = mapped_column(Integer)
    source_seq_end: Mapped[int] = mapped_column(Integer)
    summary: Mapped[str] = mapped_column(Text)
    schema_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE', index=True)

    __table_args__ = (
        Index('ix_aigc_conversation_summary_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('conversation_id', 'source_seq_start', 'source_seq_end'),
    )


class MemorySetting(Identity, Audit, Base):
    """Per-user opt-in. The absence of a row means every feature is off (privacy default)."""

    __tablename__ = 'aigc_memory_setting'
    __table_args__ = (
        Index('ix_aigc_memory_setting_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id'), unique=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    extraction_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    scope: Mapped[str] = mapped_column(String(20), default=MEMORY_PRIVATE)
    retention_days: Mapped[int] = mapped_column(Integer, default=180)


# Register the resource kind so permission helpers recognize it. Access itself goes through
# ``memory.access.memory_predicate`` because org sharing keys on ``scope``, not ``visibility``.
register_resource('memory', Memory)