from typing import Any

from pydantic import Field

from app.api.errors import PlatformDTO


class KnowledgeDTO(PlatformDTO):
    """Upstream ``AigcKnowledge`` shape plus the retrieval configuration fields."""

    id: str
    name: str
    description: str | None = None
    cover_url: str | None = None
    tags: str | None = None
    vector_store_id: str | None = None
    vector_model_id: str | None = None
    max_results: int = 5
    min_score: float = 0.0
    visibility: str = 'PRIVATE'
    status: int = 1
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class KnowledgeInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    cover_url: str | None = Field(default=None, max_length=500)
    tags: str | None = None
    vector_store_id: str | None = Field(default=None, max_length=50)
    vector_model_id: str | None = Field(default=None, max_length=50)
    max_results: int | None = Field(default=None, ge=1, le=50)
    min_score: float | None = Field(default=None, ge=0, le=1)
    visibility: str | None = Field(default=None, max_length=20)
    status: int | None = None


class DocumentDTO(PlatformDTO):
    """Upstream ``AigcDocs`` shape. Indexing state is reported honestly per document."""

    id: str
    knowledge_id: str
    name: str
    type: str = 'TEXT'
    ext: str | None = None
    size: int = 0
    url: str | None = None
    pdf_url: str | None = None
    oss_id: str | None = None
    parent_id: str | None = None
    content: str | None = None
    enabled: bool = True
    ingestion_config: str = '{}'
    embed_status: str = 'pending'
    embed_error: str | None = None
    embed_start_time: int | None = None
    embed_end_time: int | None = None
    indexing_status: int = 0
    char_count: int = 0
    segment_count: int = 0
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class DocumentInput(PlatformDTO):
    knowledge_id: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=500)
    type: str | None = Field(default=None, max_length=50)
    enabled: bool | None = None
    parent_id: str | None = Field(default=None, max_length=50)
    url: str | None = Field(default=None, max_length=1000)
    pdf_url: str | None = Field(default=None, max_length=1000)
    content: str | None = None
    ingestion_config: str | dict[str, Any] | None = None


class SegmentDTO(PlatformDTO):
    id: str
    knowledge_id: str
    docs_id: str
    name: str | None = None
    content: str
    position: int = 0
    enabled: bool = True
    content_revision: int = 1
    index_hash: str | None = None
    status: int = 0
    create_time: int
    update_time: int


class SegmentInput(PlatformDTO):
    content: str | None = None
    name: str | None = Field(default=None, max_length=200)
    enabled: bool | None = None
    position: int | None = None


class SegmentEnabledInput(PlatformDTO):
    enabled: bool


class SegmentBatchInput(PlatformDTO):
    segment_ids: list[str] = Field(default_factory=list)


class IndexInput(PlatformDTO):
    docs_ids: list[str] = Field(default_factory=list)
    chunk_size: int = Field(default=800, ge=1, le=8000)
    overlap_size: int = Field(default=100, ge=0, le=4000)
    strategy: str = Field(default='TEXT', max_length=20)


class PreviewInput(PlatformDTO):
    docs_ids: list[str] = Field(default_factory=list)
    chunk_size: int = Field(default=800, ge=1, le=8000)
    overlap_size: int = Field(default=100, ge=0, le=4000)
    strategy: str = Field(default='TEXT', max_length=20)
    chunk_limit: int | None = Field(default=None, ge=1)
    section_limit: int | None = Field(default=None, ge=1)


class RerankerConfigInput(PlatformDTO):
    mode: str = 'OFF'
    model_id: str | None = Field(default=None, max_length=50)


class RetrievalConfigInput(PlatformDTO):
    """Explicit retrieval profile; unknown values are rejected by ``parse_config``."""

    profile: str
    top_k: int = 5
    rrf_k: int = 60
    reranker: RerankerConfigInput = Field(default_factory=RerankerConfigInput)


class ReparseInput(PlatformDTO):
    """Parser/OCR profile override for one document. Empty means "keep current"."""

    parser_profile: str | None = Field(default=None, max_length=50)
    ocr_profile: str | None = Field(default=None, max_length=50)


class JobDTO(PlatformDTO):
    id: str
    kind: str
    status: str
    progress: int = 0
    attempt: int = 0
    max_attempts: int = 3
    error: str | None = None
    create_time: int
    update_time: int
