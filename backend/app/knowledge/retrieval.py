"""Scoped retrieval: vector-only (phase 1) or hybrid vector+keyword with RRF.

The knowledge base is authorized before any vector work, and the visibility/enabled/
revision filters run inside the candidate queries themselves — never after a global top-k.
The permission is checked once more before hits leave the service, so revoking a share
takes effect on the next retrieval without any cache to invalidate.

A NULL ``retrieval_config_json`` keeps the phase-1 behaviour exactly: vector search only,
missing model/generation silently skips that knowledge base. An explicit config is strict:
``HYBRID_REQUIRED`` fails when either channel is unavailable, ``HYBRID_DEGRADED`` may only
drop the keyword channel (emitting ``retrieval.degraded``), and a vector failure always
fails. The reranker only ever sees candidates that already passed authorization.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable
from uuid import uuid4

import httpx
from sqlalchemy import or_, select

from app.api.errors import PlatformError
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.billing import metering
from app.billing.entities import METRIC_MODEL_CALL, SOURCE_KNOWLEDGE_RERANK
from app.knowledge.entities import IndexGeneration, KnowledgeBase
from app.knowledge.hybrid import keyword_search, rrf_scores
from app.knowledge.reranker import rerank
from app.knowledge.retrieval_config import RetrievalConfig, parse_config
from app.knowledge.vectorstore import create_vector_store
from app.models.entities import Model
from app.models.service import ModelService
from app.settings import Settings

logger = logging.getLogger(__name__)

EventSink = Callable[[str, dict], Awaitable[None]]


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
    retrieval_source: str = 'vector'
    vector_score: float | None = None
    keyword_score: float | None = None
    rrf_score: float | None = None
    reranker_score: float | None = None
    keyword_engine: str | None = None
    extra: dict = field(default_factory=dict)

    def reference(self) -> dict:
        """Shape consumed by ``rag.retrieved`` items in docs/04-frontend-contracts.md."""
        metadata: dict = {
            'contentRevision': self.content_revision,
            'position': self.position,
            'retrievalSource': self.retrieval_source,
        }
        if self.vector_score is not None:
            metadata['vectorScore'] = self.vector_score
        if self.keyword_score is not None:
            metadata['keywordScore'] = self.keyword_score
        if self.rrf_score is not None:
            metadata['rrfScore'] = self.rrf_score
        if self.reranker_score is not None:
            metadata['rerankerScore'] = self.reranker_score
        if self.keyword_engine is not None:
            metadata['keywordEngine'] = self.keyword_engine
        return {
            'knowledgeId': self.knowledge_id,
            'knowledgeName': self.knowledge_name,
            'docsId': self.document_id,
            'docsName': self.document_name,
            'segmentId': self.segment_id,
            'segmentName': self.segment_name,
            'score': self.score,
            'content': self.content,
            'retrievalSource': self.retrieval_source,
            'metadata': metadata,
        }


def _replace(hit: KnowledgeHit, **values) -> KnowledgeHit:
    from dataclasses import replace

    return replace(hit, **values)


class RetrievalService:
    def __init__(
        self, settings: Settings, database, adapter_factory=None, client_factory=None,
        event_sink: EventSink | None = None,
    ):
        self.settings = settings
        self.database = database
        self.models = ModelService(settings)
        self.adapter_factory = adapter_factory or self.models.adapter
        self.client_factory = client_factory or httpx.AsyncClient
        self.event_sink = event_sink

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
                hits.extend(await self._search_knowledge(
                    db, knowledge, request, query,
                ))
            # Policy is re-read here: sharing may have been revoked since the lookup.
            for knowledge_id in {hit.knowledge_id for hit in hits}:
                await authorize(
                    db, principal, 'read', ResourceRef('knowledge', knowledge_id),
                )
            hits.sort(key=lambda hit: (-hit.score, hit.segment_id))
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

    async def _search_knowledge(
        self, db, knowledge: KnowledgeBase, request: RetrievalRequest, query: str,
    ) -> list[KnowledgeHit]:
        config = parse_config(
            knowledge.retrieval_config_json,
            default_top_k=knowledge.max_results or 5,
            default_rrf_k=self.settings.retrieval_rrf_k,
        )
        limit = request.top_k if request.top_k is not None else config.top_k
        limit = max(1, limit)
        if not config.hybrid:
            hits = await self._vector_hits(
                db, knowledge, request, query, limit, required=False,
            )
            return await self._maybe_rerank(db, request.principal, query, hits, config)

        # Hybrid: each channel produces its own authorized candidate ordering, then RRF
        # fuses them. The channel pool is wider than the final cut so fusion can move a
        # hit up that only one channel ranked highly.
        channel_limit = max(limit * 3, 10)
        vector_hits = await self._vector_hits(
            db, knowledge, request, query, channel_limit, required=True,
        )
        try:
            keyword = await keyword_search(
                db, request.principal, [knowledge.id], query, channel_limit,
            )
        except PlatformError:
            if config.profile == 'HYBRID_REQUIRED':
                raise
            await self._emit('retrieval.degraded', {
                'knowledgeId': knowledge.id,
                'profile': config.profile,
                'channel': 'keyword',
                'reason': 'keyword_unavailable',
            })
            hits = [_replace(hit, retrieval_source='vector') for hit in vector_hits]
            return await self._maybe_rerank(db, request.principal, query, hits, config)
        except Exception:
            if config.profile == 'HYBRID_REQUIRED':
                raise PlatformError(
                    'RETRIEVAL_CHANNEL_UNAVAILABLE', '关键词检索通道不可用', 503,
                )
            await self._emit('retrieval.degraded', {
                'knowledgeId': knowledge.id,
                'profile': config.profile,
                'channel': 'keyword',
                'reason': 'keyword_unavailable',
            })
            hits = [_replace(hit, retrieval_source='vector') for hit in vector_hits]
            return await self._maybe_rerank(db, request.principal, query, hits, config)

        vector_ids = [hit.segment_id for hit in vector_hits]
        keyword_ids = [hit.segment_id for hit in keyword.hits]
        fused = rrf_scores(vector_ids, keyword_ids, config.rrf_k)
        vector_by_id = {hit.segment_id: hit for hit in vector_hits}
        keyword_by_id = {hit.segment_id: hit for hit in keyword.hits}

        hits: list[KnowledgeHit] = []
        for segment_id, entry in fused.items():
            vector_hit = vector_by_id.get(segment_id)
            keyword_hit = keyword_by_id.get(segment_id)
            if vector_hit is not None and keyword_hit is not None:
                source = 'hybrid'
                base = _replace(
                    vector_hit,
                    score=float(entry['rrf']),
                    retrieval_source=source,
                    keyword_score=keyword_hit.score,
                    rrf_score=float(entry['rrf']),
                    keyword_engine=keyword.engine,
                )
            elif vector_hit is not None:
                source = 'vector'
                base = _replace(
                    vector_hit,
                    score=float(entry['rrf']),
                    retrieval_source=source,
                    rrf_score=float(entry['rrf']),
                    keyword_engine=keyword.engine,
                )
            else:
                assert keyword_hit is not None
                source = 'keyword'
                # A keyword-only hit arrives as a ``KeywordHit``; promote it to the
                # unified ``KnowledgeHit`` shape the rest of the pipeline expects.
                base = KnowledgeHit(
                    knowledge_id=keyword_hit.knowledge_id,
                    knowledge_name=keyword_hit.knowledge_name,
                    document_id=keyword_hit.document_id,
                    document_name=keyword_hit.document_name,
                    segment_id=keyword_hit.segment_id,
                    segment_name=keyword_hit.segment_name,
                    content=keyword_hit.content,
                    content_revision=keyword_hit.content_revision,
                    position=keyword_hit.position,
                    score=float(entry['rrf']),
                    retrieval_source=source,
                    vector_score=None,
                    keyword_score=keyword_hit.score,
                    rrf_score=float(entry['rrf']),
                    keyword_engine=keyword.engine,
                )
            hits.append(base)
        hits.sort(key=lambda hit: (-hit.score, hit.segment_id))
        hits = hits[:channel_limit]
        return await self._maybe_rerank(db, request.principal, query, hits, config)

    async def _maybe_rerank(
        self, db, principal: Principal, query: str, hits: list[KnowledgeHit],
        config: RetrievalConfig,
    ) -> list[KnowledgeHit]:
        if config.reranker_mode == 'OFF' or not hits:
            return hits
        # Reranking is a provider egress outside the model adapter, so it is metered
        # directly here. Reusing the caller's session keeps it in the retrieval
        # transaction instead of opening a second writer.
        await metering.record(
            metric=METRIC_MODEL_CALL,
            quantity=1,
            organization_id=principal.organization_id,
            source=SOURCE_KNOWLEDGE_RERANK,
            resource_type='rerank',
            idempotency_key=f'rerank:{uuid4().hex}',
            db=db,
        )
        try:
            scores = await rerank(
                self.settings,
                query=query,
                documents=[hit.content for hit in hits],
                model_id=config.reranker_model_id,
                client_factory=self.client_factory,
            )
        except PlatformError:
            if config.reranker_mode == 'REQUIRED':
                raise
            await self._emit('retrieval.degraded', {
                'profile': config.profile,
                'channel': 'reranker',
                'reason': 'reranker_unavailable',
            })
            return hits
        reranked = [
            _replace(hit, score=score, reranker_score=score)
            for hit, score in zip(hits, scores)
        ]
        reranked.sort(key=lambda hit: (-hit.score, hit.segment_id))
        return reranked

    async def _vector_hits(
        self, db, knowledge: KnowledgeBase, request: RetrievalRequest, query: str,
        limit: int, *, required: bool,
    ) -> list[KnowledgeHit]:
        if not knowledge.vector_model_id:
            return self._unavailable(knowledge, required, '向量模型未配置')
        model = await db.get(Model, knowledge.vector_model_id)
        if (
            model is None
            or model.organization_id != knowledge.organization_id
            or model.type != 'EMBEDDINGS'
        ):
            return self._unavailable(knowledge, required, '向量模型不存在')
        generations = list(await db.scalars(select(IndexGeneration).where(
            IndexGeneration.knowledge_id == knowledge.id,
            IndexGeneration.status == 'active',
        )))
        if not generations:
            return self._unavailable(knowledge, required, '索引尚未建立')

        async with self.client_factory() as client:
            embedder = await self.adapter_factory(db, model, client)
            # The query embedding is a provider call metered by the instrumented adapter.
            # Reuse this retrieval transaction so the usage write does not open a second
            # writer while these rows are still being read (SQLite would lock).
            with metering.bind_session(db, organization_id=knowledge.organization_id):
                embedded = await embedder.embed([query])
        if not embedded.vectors:
            return []
        vector = embedded.vectors[0]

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
                    retrieval_source='vector',
                    vector_score=item.score,
                ))
        hits.sort(key=lambda hit: (-hit.score, hit.segment_id))
        return hits

    @staticmethod
    def _unavailable(
        knowledge: KnowledgeBase, required: bool, reason: str,
    ) -> list[KnowledgeHit]:
        if required:
            raise PlatformError(
                'RETRIEVAL_CHANNEL_UNAVAILABLE', f'向量检索通道不可用：{reason}', 503,
            )
        return []

    async def _emit(self, kind: str, payload: dict) -> None:
        event = {'kind': kind, **payload}
        if self.event_sink is None:
            logger.warning('retrieval event without sink: %s', event)
            return
        try:
            await self.event_sink(kind, event)
        except Exception:
            # Emitting observability must never break retrieval.
            logger.exception('retrieval event sink failed')
