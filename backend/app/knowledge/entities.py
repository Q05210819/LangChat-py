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


class KnowledgeBase(Identity, Audit, Base):
    """Knowledge base scope and retrieval configuration.

    ``visibility`` is the single source of truth for access: PRIVATE is owner-only, ORG is
    readable/usable by the organization but still owner-writable.
    """

    __tablename__ = 'aigc_knowledge'
    __table_args__ = (
        Index('ix_aigc_knowledge_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    owner_id: Mapped[str] = mapped_column(ForeignKey('users.id'), index=True)
    department_id: Mapped[str | None] = mapped_column(String(50), index=True)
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
    # M4 retrieval profile (VECTOR_ONLY/HYBRID_*), topK, RRF k and reranker settings.
    # NULL keeps the phase-1 vector-only behaviour for knowledge bases never configured.
    retrieval_config_json: Mapped[str | None] = mapped_column(Text)


class KnowledgeDocument(Identity, Audit, Base):
    """Uploaded document plus its indexing state; segments cascade with the document."""

    __tablename__ = 'aigc_docs'
    __table_args__ = (
        Index('ix_aigc_docs_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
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
    active_generation_id: Mapped[str | None] = mapped_column(String(50))
    # Desired parser/OCR fingerprint and the one that produced the current segments.
    # They differ exactly for dirty documents that reconciliation should reparse.
    parser_fingerprint: Mapped[str | None] = mapped_column(String(200))
    last_parsed_fingerprint: Mapped[str | None] = mapped_column(String(200))


class KnowledgeSegment(Identity, Audit, Base):
    """A chunk of a document. Editing bumps ``content_revision`` and clears ``index_hash``."""

    __tablename__ = 'aigc_segment'
    __table_args__ = (
        Index('ix_aigc_segment_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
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


class IndexGeneration(Identity, Audit, Base):
    """One build of a document index.

    Vectors are written into a generation-specific collection while ``status`` is
    ``building``; only the generation that is still current may become ``active``.
    ``fingerprint``/``dimension`` pin the embedding space so vectors from different
    models are never mixed.
    """

    __tablename__ = 'aigc_index_generation'
    __table_args__ = (
        Index('ix_aigc_index_generation_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_knowledge.id', ondelete='CASCADE'), index=True,
    )
    document_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_docs.id', ondelete='CASCADE'), index=True,
    )
    embedding_model_id: Mapped[str] = mapped_column(String(50))
    fingerprint: Mapped[str] = mapped_column(String(200))
    dimension: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default='building', index=True)
    collection: Mapped[str] = mapped_column(String(80))
    segment_count: Mapped[int] = mapped_column(Integer, default=0)
    activated_at: Mapped[int | None] = mapped_column(BigInteger)


class SegmentVector(Identity, Audit, Base):
    """Exact-search vector row used when pgvector is not available.

    PostgreSQL builds use a system-named ``vector(N)`` collection instead; this table
    keeps the same (generation, segment, content_revision) key on SQLite so retrieval
    semantics can be verified without a vector database.
    """

    __tablename__ = 'aigc_segment_vector'
    __table_args__ = (
        UniqueConstraint('generation_id', 'segment_id'),
        Index(
            'ix_aigc_segment_vector_organization_id_generation_id',
            'organization_id', 'generation_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    generation_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_index_generation.id', ondelete='CASCADE'), index=True,
    )
    segment_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_segment.id', ondelete='CASCADE'), index=True,
    )
    knowledge_id: Mapped[str] = mapped_column(String(50), index=True)
    document_id: Mapped[str] = mapped_column(String(50), index=True)
    content_revision: Mapped[int] = mapped_column(Integer)
    dimension: Mapped[int] = mapped_column(Integer)
    embedding: Mapped[str] = mapped_column(Text)


class SegmentSearch(Identity, Audit, Base):
    """Keyword-search mirror of one segment, kept revision-consistent with it.

    PostgreSQL queries it with ``to_tsvector``/``plainto_tsquery``; SQLite tests use the
    deterministic lexical adapter in ``hybrid.py`` over the same rows. The row is only a
    candidate source: authorization still runs against ``aigc_knowledge`` in SQL.
    """

    __tablename__ = 'aigc_segment_search'
    __table_args__ = (
        UniqueConstraint('segment_id'),
        Index(
            'ix_aigc_segment_search_organization_id_document_id',
            'organization_id', 'document_id',
        ),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    segment_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_segment.id', ondelete='CASCADE'), index=True,
    )
    knowledge_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_knowledge.id', ondelete='CASCADE'), index=True,
    )
    document_id: Mapped[str] = mapped_column(
        ForeignKey('aigc_docs.id', ondelete='CASCADE'), index=True,
    )
    content_revision: Mapped[int] = mapped_column(Integer, default=1)
    search_text: Mapped[str] = mapped_column(Text)


register_resource('knowledge', KnowledgeBase)
