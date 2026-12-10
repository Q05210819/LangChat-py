"""Milvus vector storage through the REST v2 API (no Milvus SDK dependency).

Each index generation owns one Milvus collection named after
``IndexGeneration.collection``. The collection is created with the generation's dimension
and a COSINE index, so vectors from different embedding models can never mix. Search
applies the knowledge filter inside Milvus, then hydrates the surviving candidates from
SQL and re-checks the live revision/enabled/visibility rules there — the database remains
the source of truth even if the vector index is stale.

The upload path never contacts Milvus lazily: a missing ``LANGNEXA_MILVUS_URI`` fails
explicitly instead of silently pretending indexing succeeded.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.db import Database
from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
)
from app.knowledge.pgvector import VectorHit
from app.settings import Settings

ClientFactory = Callable[[], httpx.AsyncClient]

_COLLECTIONS = '/v2/vectordb/collections'
_ENTITIES = '/v2/vectordb/entities'


def _not_configured() -> PlatformError:
    return PlatformError(
        'KNOWLEDGE_VECTOR_NOT_CONFIGURED',
        '未配置 Milvus 连接（LANGNEXA_MILVUS_URI），向量后端不可用',
        503,
    )


def _quote_id(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


class MilvusVectorStore:
    """Generation-scoped collection with SQL hydration of search candidates."""

    def __init__(
        self,
        db: Database | AsyncSession,
        generation: IndexGeneration,
        settings: Settings,
        client_factory: ClientFactory | None = None,
    ):
        self.db = db
        self.generation = generation
        self.settings = settings
        self.client_factory = client_factory or (
            lambda: httpx.AsyncClient(timeout=settings.milvus_timeout_seconds)
        )

    @property
    def collection(self) -> str:
        return self.generation.collection

    # -- HTTP ------------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {'Content-Type': 'application/json'}
        token = self.settings.milvus_token
        if token is not None and token.get_secret_value():
            headers['Authorization'] = f'Bearer {token.get_secret_value()}'
        return headers

    async def _post(self, path: str, payload: dict[str, Any]) -> Any:
        uri = (self.settings.milvus_uri or '').strip()
        if not uri:
            raise _not_configured()
        url = f'{uri.rstrip("/")}{path}'
        try:
            async with self.client_factory() as client:
                response = await client.post(
                    url, json=payload, headers=self._headers(),
                    timeout=self.settings.milvus_timeout_seconds,
                )
        except httpx.TimeoutException as exc:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_TIMEOUT', 'Milvus 请求超时', 504,
            ) from exc
        except httpx.TransportError as exc:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_UNAVAILABLE', 'Milvus 服务不可用', 502,
            ) from exc

        # Do not echo the upstream body: Milvus errors can include the request target or
        # credentials, and the platform error message reaches API callers.
        if response.status_code in (401, 403):
            raise PlatformError(
                'KNOWLEDGE_VECTOR_AUTH_FAILED', 'Milvus 认证失败', 502,
            )
        if response.status_code == 429:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_RATE_LIMITED', 'Milvus 请求被限流', 429,
            )
        if response.status_code >= 400:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_UPSTREAM_ERROR', 'Milvus 返回错误', 502,
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_INVALID_RESPONSE', 'Milvus 响应不是合法 JSON', 502,
            ) from exc
        if not isinstance(body, dict):
            raise PlatformError(
                'KNOWLEDGE_VECTOR_INVALID_RESPONSE', 'Milvus 响应结构无效', 502,
            )
        code = body.get('code', 0)
        try:
            logical = int(code)
        except (TypeError, ValueError):
            logical = -1
        if logical != 0:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_UPSTREAM_ERROR',
                f'Milvus 返回错误码 {logical}',
                502,
            )
        return body.get('data')

    # -- writes ----------------------------------------------------------------------

    async def clear(self) -> None:
        self._require_uri()
        existing = await self._post(
            f'{_COLLECTIONS}/has', {'collectionName': self.collection},
        )
        if self._has_collection(existing):
            await self._post(
                f'{_COLLECTIONS}/drop', {'collectionName': self.collection},
            )
        await self._create_collection()
        await self._load_collection()

    async def drop_collection(self) -> None:
        """Drop the collection without recreating it (tenant purge)."""
        self._require_uri()
        existing = await self._post(
            f'{_COLLECTIONS}/has', {'collectionName': self.collection},
        )
        if self._has_collection(existing):
            await self._post(
                f'{_COLLECTIONS}/drop', {'collectionName': self.collection},
            )

    async def add_many(
        self, items: list[tuple[KnowledgeSegment, tuple[float, ...]]],
    ) -> None:
        if not items:
            return
        self._require_uri()
        data = [
            {
                'segment_id': segment.id,
                'knowledge_id': segment.knowledge_id,
                'document_id': segment.document_id,
                'content_revision': int(segment.content_revision),
                'embedding': [float(value) for value in vector],
            }
            for segment, vector in items
        ]
        await self._post(f'{_ENTITIES}/insert', {
            'collectionName': self.collection,
            'data': data,
        })

    # -- reads -----------------------------------------------------------------------

    async def search(
        self, embedding: tuple[float, ...], knowledge_ids: list[str], limit: int,
    ) -> list[VectorHit]:
        if not knowledge_ids or limit <= 0:
            return []
        self._require_uri()
        if len(embedding) != int(self.generation.dimension):
            raise PlatformError(
                'KNOWLEDGE_VECTOR_DIMENSION_MISMATCH',
                '查询向量维度与索引版本不一致',
                502,
            )
        await self._verify_dimension()
        filter_expression = 'knowledge_id in [' + ', '.join(
            _quote_id(knowledge_id) for knowledge_id in knowledge_ids
        ) + ']'
        data = await self._post(f'{_ENTITIES}/search', {
            'collectionName': self.collection,
            'data': [[float(value) for value in embedding]],
            'annsField': 'embedding',
            'filter': filter_expression,
            'limit': int(limit),
            'outputFields': [
                'segment_id', 'knowledge_id', 'document_id', 'content_revision',
            ],
            'searchParams': {'metricType': 'COSINE', 'params': {}},
        })
        candidates = self._candidates(data)
        return await self._hydrate(candidates, knowledge_ids, limit)

    async def _hydrate(
        self, candidates: list[dict[str, Any]], knowledge_ids: list[str], limit: int,
    ) -> list[VectorHit]:
        if not candidates:
            return []
        segment_ids = [candidate['segment_id'] for candidate in candidates]
        async with self._session() as session:
            rows = await session.execute(
                select(KnowledgeSegment, KnowledgeDocument, KnowledgeBase)
                .join(
                    KnowledgeDocument,
                    KnowledgeDocument.id == KnowledgeSegment.document_id,
                )
                .join(
                    KnowledgeBase, KnowledgeBase.id == KnowledgeSegment.knowledge_id,
                )
                .where(
                    KnowledgeSegment.id.in_(segment_ids),
                    KnowledgeSegment.knowledge_id.in_(knowledge_ids),
                    KnowledgeSegment.enabled.is_(True),
                    KnowledgeDocument.enabled.is_(True),
                    KnowledgeBase.status == 1,
                )
            )
            live = {segment.id: (segment, document, knowledge) for segment, document, knowledge in rows}

        hits: list[VectorHit] = []
        for candidate in candidates:
            row = live.get(candidate['segment_id'])
            if row is None:
                continue
            segment, document, knowledge = row
            # A segment edited after indexing must not be served with its old vector.
            if int(segment.content_revision) != candidate['content_revision']:
                continue
            hits.append(VectorHit(
                segment_id=segment.id,
                knowledge_id=knowledge.id,
                knowledge_name=knowledge.name,
                document_id=document.id,
                document_name=document.name,
                segment_name=segment.name,
                position=segment.position or 0,
                content=segment.content,
                content_revision=int(segment.content_revision),
                score=float(candidate['score']),
            ))
            if len(hits) >= limit:
                break
        return hits

    # -- helpers ---------------------------------------------------------------------

    def _require_uri(self) -> None:
        if not (self.settings.milvus_uri or '').strip():
            raise _not_configured()

    @staticmethod
    def _has_collection(data: Any) -> bool:
        if isinstance(data, dict):
            value = data.get('has', False)
        else:
            value = data
        return bool(value)

    async def _create_collection(self) -> None:
        await self._post(f'{_COLLECTIONS}/create', {
            'collectionName': self.collection,
            'schema': {
                'autoID': False,
                'enableDynamicField': False,
                'fields': [
                    {
                        'fieldName': 'segment_id', 'dataType': 'VarChar',
                        'isPrimary': True,
                        'elementTypeParams': {'max_length': '64'},
                    },
                    {
                        'fieldName': 'knowledge_id', 'dataType': 'VarChar',
                        'elementTypeParams': {'max_length': '64'},
                    },
                    {
                        'fieldName': 'document_id', 'dataType': 'VarChar',
                        'elementTypeParams': {'max_length': '64'},
                    },
                    {'fieldName': 'content_revision', 'dataType': 'Int64'},
                    {
                        'fieldName': 'embedding', 'dataType': 'FloatVector',
                        'elementTypeParams': {'dim': int(self.generation.dimension)},
                    },
                ],
            },
            'indexParams': [{
                'fieldName': 'embedding',
                'indexName': 'embedding',
                'metricType': 'COSINE',
                'params': {'index_type': 'AUTOINDEX'},
            }],
        })

    async def _load_collection(self) -> None:
        await self._post(
            f'{_COLLECTIONS}/load', {'collectionName': self.collection},
        )

    async def _verify_dimension(self) -> None:
        existing = await self._post(
            f'{_COLLECTIONS}/has', {'collectionName': self.collection},
        )
        if not self._has_collection(existing):
            return
        described = await self._post(
            f'{_COLLECTIONS}/describe', {'collectionName': self.collection},
        )
        fields = (described or {}).get('fields') if isinstance(described, dict) else None
        dimension: int | None = None
        for field in fields or []:
            if not isinstance(field, dict) or field.get('fieldName') != 'embedding':
                continue
            params = field.get('elementTypeParams') or {}
            try:
                dimension = int(params.get('dim'))
            except (TypeError, ValueError):
                dimension = None
        if dimension is None:
            raise PlatformError(
                'KNOWLEDGE_VECTOR_INVALID_RESPONSE',
                'Milvus 集合缺少 embedding 维度信息',
                502,
            )
        if dimension != int(self.generation.dimension):
            raise PlatformError(
                'KNOWLEDGE_VECTOR_DIMENSION_MISMATCH',
                'Milvus 集合维度与索引版本不一致',
                502,
            )

    @staticmethod
    def _candidates(data: Any) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for item in data or []:
            if not isinstance(item, dict):
                raise PlatformError(
                    'KNOWLEDGE_VECTOR_INVALID_RESPONSE', 'Milvus 搜索结果结构无效', 502,
                )
            entity = item.get('entity')
            if not isinstance(entity, dict):
                entity = {}
            segment_id = entity.get('segment_id') or item.get('id')
            if not segment_id:
                continue
            try:
                revision = int(entity.get('content_revision'))
            except (TypeError, ValueError):
                # Missing revision means the vector cannot be proven current; skip it.
                continue
            try:
                score = float(item.get('distance'))
            except (TypeError, ValueError):
                continue
            candidates.append({
                'segment_id': str(segment_id),
                'content_revision': revision,
                'score': score,
            })
        return candidates

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        if isinstance(self.db, Database):
            async with self.db.sessions() as session:
                yield session
        else:
            yield self.db


async def drop_collection(
    settings: Settings, collection: str, client_factory: ClientFactory | None = None,
) -> None:
    """Drop one Milvus collection for the tenant purge path.

    Mirrors :meth:`MilvusVectorStore.drop_collection` without needing a live generation
    row: purge reads the collection name from ``aigc_index_generation`` and removes it
    even if the generation row is being deleted in the same step. An unconfigured Milvus
    raises ``KNOWLEDGE_VECTOR_NOT_CONFIGURED``; the purge step then fails and retries
    rather than silently skipping the external data.
    """
    store = MilvusVectorStore.__new__(MilvusVectorStore)
    store.db = None
    store.generation = SimpleNamespace(collection=collection)
    store.settings = settings
    store.client_factory = client_factory or (
        lambda: httpx.AsyncClient(timeout=settings.milvus_timeout_seconds)
    )
    await store.drop_collection()
