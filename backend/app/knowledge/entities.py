from sqlalchemy import BigInteger, Boolean, Double, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.auth.entities import Audit, Identity
from app.db import Base


class KnowledgeBase(Identity, Audit, Base):
    """Knowledge base scope and retrieval configuration.

    ``visibility`` is the single source of truth for access: PRIVATE is owner-only, ORG is
    readable/usable by the organization but still owner-writable.
    """

    __tablename__ = 'aigc_knowledge'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(Text)
    cover_url: Mapped[str | None] = mapped_column(String(500))
    tags: Mapped[str | None] = mapped_column(Text)
    vector_store_id: Mapped[str | None] = mapped_column(String(50))
    vector_model_id: Mapped[str | None] = mapped_column(String(50))
    max_results: Mapped[int] = mapped_column(Integer, default=5)
    min_score: Mapped[float] = mapped_column(Double, default=0.0)
    visibility: Mapped[str] = mapped_column(String(20), default='PRIVATE')
    status: Mapped[int] = mapped_column(Integer, default=1)


class KnowledgeDocument(Identity, Audit, Base):
    """Uploaded document plus its indexing state; segments cascade with the document."""

    __tablename__ = 'aigc_docs'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_knowledge.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    oss_id: Mapped[str | None] = mapped_column(
        ForeignKey('aigc_oss.id', ondelete='SET NULL'),
    )
    parent_id: Mapped[str | None] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(500))
    type: Mapped[str] = mapped_column(String(50), default='TEXT')
    ext: Mapped[str | None] = mapped_column(String(20))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    url: Mapped[str | None] = mapped_column(String(1000))
    pdf_url: Mapped[str | None] = mapped_column(String(1000))
    content: Mapped[str | None] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    ingestion_config: Mapped[str] = mapped_column(Text, default='{}')
    embed_status: Mapped[str] = mapped_column(String(20), default='pending')
    embed_error: Mapped[str | None] = mapped_column(Text)
    embed_start_time: Mapped[int | None] = mapped_column(BigInteger)
    embed_end_time: Mapped[int | None] = mapped_column(BigInteger)
    indexing_status: Mapped[int] = mapped_column(Integer, default=0)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    segment_count: Mapped[int] = mapped_column(Integer, default=0)


class KnowledgeSegment(Identity, Audit, Base):
    """A chunk of a document. Editing bumps ``content_revision`` and clears ``index_hash``."""

    __tablename__ = 'aigc_segment'

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_knowledge.id', ondelete='CASCADE'), index=True,
    )
    document_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_docs.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str | None] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(Integer, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    content_revision: Mapped[int] = mapped_column(Integer, default=1)
    index_hash: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[int] = mapped_column(Integer, default=0)
    source: Mapped[str] = mapped_column(Text, default='{}')
