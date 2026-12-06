"""Select the vector store backend from configuration.

``PGVECTOR`` (the default) keeps using the exact/pgvector store; ``MILVUS`` routes the same
generation-scoped interface to the REST client. An unknown backend fails closed rather
than silently falling back to local storage.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.knowledge.entities import IndexGeneration
from app.knowledge.milvus import MilvusVectorStore
from app.knowledge.pgvector import VectorStore
from app.settings import Settings


def create_vector_store(
    settings: Settings, db: AsyncSession, generation: IndexGeneration,
) -> VectorStore | MilvusVectorStore:
    backend = (settings.vector_backend or 'PGVECTOR').strip().upper()
    if backend == 'MILVUS':
        return MilvusVectorStore(db, generation, settings)
    if backend == 'PGVECTOR':
        return VectorStore(db, generation, hnsw_enabled=settings.knowledge_vector_hnsw_enabled)
    raise PlatformError(
        'KNOWLEDGE_VECTOR_BACKEND_UNSUPPORTED',
        f'不支持的向量后端：{settings.vector_backend}',
        400,
    )
