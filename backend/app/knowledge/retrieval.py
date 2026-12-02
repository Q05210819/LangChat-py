"""Scoped retrieval over active index generations.

The knowledge base is authorized before any vector work, and the visibility/enabled/
revision filters run inside the vector query itself — never after a global top-k. The
permission is checked once more before hits leave the service, so revoking a share takes
effect on the next retrieval without any cache to invalidate.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from sqlalchemy import or_, select

from app.api.errors import PlatformError
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.knowledge.entities import IndexGeneration, KnowledgeBase
from app.knowledge.vectorstore import create_vector_store
from app.models.entities import Model
from app.models.service import ModelService
from app.settings import Settings


@dataclass(frozen=True)
class RetrievalRequest:
    principal: Principal
    knowledge_ids: list[str]
    query: str
    top_k: int | None = None
    min_score: float | None = None
    agent_revision_id: str | None = None


@dataclass(frozen=True)
class KnowledgeHit:
    knowledge_id: str
    knowledge_name: str
    document_id: str
    document_name: str
    segment_id: str
    segment_name: str | None
    content: str
    content_revision: int
    position: int
    score: float

    def reference(self) -> dict:
        """Shape consumed by ``rag.retrieved`` items in docs/04-frontend-contracts.md."""
        return {
            'knowledgeId': self.knowledge_id,
            'knowledgeName': self.knowledge_name,
            'docsId': self.document_id,
            'docsName': self.document_name,
            'segmentId': self.segment_id,
            'segmentName': self.segment_name,
            'score': self.score,
            'content': self.content,
            'metadata': {
                'contentRevision': self.content_revision,
                'position': self.position,
            },
        }


class RetrievalService:
    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
    ):
        self.settings = settings
        self.database = database
        self.models = ModelService(settings)
        self.adapter_factory = adapter_factory or self.models.adapter
        self.client_factory = client_factory or httpx.AsyncClient

    async def retrieve(self, request: RetrievalRequest) -> list[KnowledgeHit]:
        principal = request.principal
        if principal.kind not in ('USER', 'API_KEY') or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        query = (request.query or '').strip()
        if not query:
            return []

        async with self.database.sessions.begin() as db:
            knowledge_bases = await self._scoped(db, principal, request.knowledge_ids)
            if not knowledge_bases:
                return []
            hits: list[KnowledgeHit] = []
            for knowledge in knowledge_bases:
                hits.extend(await self._search(db, knowledge, request, query))
            # Policy is re-read here: sharing may have been revoked since the lookup.
            for knowledge_id in {hit.knowledge_id for hit in hits}:
                await authorize(
                    db, principal, 'read', ResourceRef('knowledge', knowledge_id),
                )
            hits.sort(key=lambda hit: hit.score, reverse=True)
            top_k = request.top_k
            if top_k is None:
                top_k = max((knowledge.max_results or 5) for knowledge in knowledge_bases)
            return hits[:max(1, top_k)]

    async def _scoped(
        self, db, principal: Principal, knowledge_ids: list[str],
    ) -> list[KnowledgeBase]:
        if knowledge_ids:
            rows: list[KnowledgeBase] = []
            for knowledge_id in dict.fromkeys(knowledge_ids):
                row = await db.scalar(select(KnowledgeBase).where(
                    KnowledgeBase.id == knowledge_id,
                    KnowledgeBase.organization_id == principal.organization_id,
                ))
                if row is None:
                    # Do not reveal whether a foreign or deleted knowledge base exists.
                    raise PlatformError('AUTH_403', '无权限访问', 403)
                await authorize(db, principal, 'read', ResourceRef('knowledge', row.id))
                if row.status == 1:
                    rows.append(row)
            return rows
        if principal.kind == 'API_KEY':
            # A key has no ambient scope: only the knowledge bases granted by its bound
            # revision (passed explicitly) are reachable.
            return []
        rows = await db.scalars(select(KnowledgeBase).where(
            KnowledgeBase.organization_id == principal.organization_id,
            KnowledgeBase.status == 1,
            or_(
                KnowledgeBase.owner_id == principal.user_id,
                KnowledgeBase.visibility == 'ORG',
            ),
        ))
        return list(rows)

    async def _search(
        self, db, knowledge: KnowledgeBase, request: RetrievalRequest, query: str,
    ) -> list[KnowledgeHit]:
        if not knowledge.vector_model_id:
            return []
        model = await db.get(Model, knowledge.vector_model_id)
        if (
            model is None
            or model.organization_id != knowledge.organization_id
            or model.type != 'EMBEDDINGS'
        ):
            return []
        generations = list(await db.scalars(select(IndexGeneration).where(
            IndexGeneration.knowledge_id == knowledge.id,
            IndexGeneration.status == 'active',
        )))
        if not generations:
            return []

        async with self.client_factory() as client:
            embedder = await self.adapter_factory(db, model, client)
            embedded = await embedder.embed([query])
        if not embedded.vectors:
            return []
        vector = embedded.vectors[0]

        limit = request.top_k if request.top_k is not None else (knowledge.max_results or 5)
        threshold = (
            request.min_score if request.min_score is not None
            else (knowledge.min_score or 0.0)
        )
        hits: list[KnowledgeHit] = []
        for generation in generations:
            if generation.dimension != len(vector):
                continue
            for item in await create_vector_store(
                self.settings, db, generation,
            ).search(vector, [knowledge.id], max(1, limit)):
                # A non-positive cosine means no shared direction; it is not a hit even
                # when the configured threshold is 0.0.
                if item.score <= threshold:
                    continue
                hits.append(KnowledgeHit(
                    knowledge_id=item.knowledge_id,
                    knowledge_name=item.knowledge_name,
                    document_id=item.document_id,
                    document_name=item.document_name,
                    segment_id=item.segment_id,
                    segment_name=item.segment_name,
                    content=item.content,
                    content_revision=item.content_revision,
                    position=item.position,
                    score=item.score,
                ))
        return hits
