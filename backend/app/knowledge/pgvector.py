"""Vector storage behind one interface.

Production uses PostgreSQL + pgvector: every index generation owns a system-named
``vector(N)`` collection, so vectors from different embedding models or dimensions can
never be mixed. SQLite has no pgvector; the exact store keeps the same
(generation, segment, content_revision) key and computes cosine similarity after the SQL
filters, which is enough to verify retrieval semantics without pretending pgvector ran.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from sqlalchemy import bindparam, delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.knowledge.entities import (
    IndexGeneration,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
    SegmentVector,
)

_TABLE_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')

# pgvector's HNSW index only supports ``vector`` columns up to this many dimensions.
_HNSW_MAX_DIMENSION = 2000


async def drop_collection(db: AsyncSession, collection: str) -> None:
    """Drop one vector collection table (PostgreSQL only).

    SQLite has no pgvector collections, so the call is a no-op there. The identifier is
    validated with the same strict pattern ``VectorStore._table`` uses; a name that fails
    it is rejected rather than interpolated into DDL.
    """
    if db.get_bind().dialect.name != 'postgresql':
        return
    if not _TABLE_NAME.match(collection or ''):
        raise ValueError(f'Invalid vector collection name: {collection!r}')
    await db.execute(text(f'DROP TABLE IF EXISTS {collection}'))


@dataclass(frozen=True)
class VectorHit:
    segment_id: str
    knowledge_id: str
    knowledge_name: str
    document_id: str
    document_name: str
    segment_name: str | None
    position: int
    content: str
    content_revision: int
    score: float


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    if len(left) != len(right):
        return 0.0
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if not left_norm or not right_norm:
        return 0.0
    return dot / (left_norm * right_norm)


def _literal(vector: tuple[float, ...]) -> str:
    return '[' + ','.join(repr(float(value)) for value in vector) + ']'


class VectorStore:
    def __init__(
        self, db: AsyncSession, generation: IndexGeneration, hnsw_enabled: bool = True,
    ):
        self.db = db
        self.generation = generation
        self.hnsw_enabled = hnsw_enabled
        self.is_postgres = db.get_bind().dialect.name == 'postgresql'

    # -- writes ----------------------------------------------------------------------

    async def clear(self) -> None:
        if self.is_postgres:
            await self._ensure_collection()
            await self.db.execute(text(f'DELETE FROM {self._table()}'))
            return
        await self.db.execute(delete(SegmentVector).where(
            SegmentVector.generation_id == self.generation.id,
        ))

    async def add_many(
        self, items: list[tuple[KnowledgeSegment, tuple[float, ...]]],
    ) -> None:
        if not items:
            return
        if self.is_postgres:
            await self._ensure_collection()
            statement = text(
                f'INSERT INTO {self._table()} '
                '(segment_id, knowledge_id, document_id, content_revision, embedding) '
                'VALUES (:segment_id, :knowledge_id, :document_id, :content_revision, '
                'CAST(:embedding AS vector)) '
                'ON CONFLICT (segment_id) DO UPDATE SET '
                'knowledge_id = EXCLUDED.knowledge_id, '
                'document_id = EXCLUDED.document_id, '
                'content_revision = EXCLUDED.content_revision, '
                'embedding = EXCLUDED.embedding'
            )
            for segment, vector in items:
                await self.db.execute(statement, {
                    'segment_id': segment.id,
                    'knowledge_id': segment.knowledge_id,
                    'document_id': segment.document_id,
                    'content_revision': segment.content_revision,
                    'embedding': _literal(vector),
                })
            return
        for segment, vector in items:
            self.db.add(SegmentVector(
                organization_id=self.generation.organization_id,
                generation_id=self.generation.id,
                segment_id=segment.id,
                knowledge_id=segment.knowledge_id,
                document_id=segment.document_id,
                content_revision=segment.content_revision,
                dimension=len(vector),
                embedding=json.dumps(list(vector)),
            ))

    # -- reads -----------------------------------------------------------------------

    async def search(
        self, embedding: tuple[float, ...], knowledge_ids: list[str], limit: int,
    ) -> list[VectorHit]:
        if not knowledge_ids or limit <= 0:
            return []
        if self.is_postgres:
            return await self._search_postgres(embedding, knowledge_ids, limit)
        return await self._search_exact(embedding, knowledge_ids, limit)

    async def _search_exact(
        self, embedding: tuple[float, ...], knowledge_ids: list[str], limit: int,
    ) -> list[VectorHit]:
        rows = await self.db.execute(
            select(SegmentVector, KnowledgeSegment, KnowledgeDocument, KnowledgeBase)
            .join(KnowledgeSegment, KnowledgeSegment.id == SegmentVector.segment_id)
            .join(KnowledgeDocument, KnowledgeDocument.id == KnowledgeSegment.document_id)
            .join(KnowledgeBase, KnowledgeBase.id == KnowledgeSegment.knowledge_id)
            .where(
                SegmentVector.generation_id == self.generation.id,
                SegmentVector.knowledge_id.in_(knowledge_ids),
                SegmentVector.content_revision == KnowledgeSegment.content_revision,
                KnowledgeSegment.enabled.is_(True),
                KnowledgeDocument.enabled.is_(True),
                KnowledgeBase.status == 1,
            )
        )
        hits: list[VectorHit] = []
        for stored, segment, document, knowledge in rows:
            try:
                vector = tuple(float(value) for value in json.loads(stored.embedding))
            except (TypeError, ValueError, json.JSONDecodeError):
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
                content_revision=segment.content_revision,
                score=_cosine(embedding, vector),
            ))
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return hits[:limit]

    async def _search_postgres(
        self, embedding: tuple[float, ...], knowledge_ids: list[str], limit: int,
    ) -> list[VectorHit]:
        await self._ensure_collection()
        statement = text(
            f'SELECT sv.segment_id, sv.content_revision, s.content, s.name, s.position, '
            f'd.id AS document_id, d.name AS document_name, '
            f'k.id AS knowledge_id, k.name AS knowledge_name, '
            f'1 - (sv.embedding <=> CAST(:embedding AS vector)) AS score '
            f'FROM {self._table()} sv '
            f'JOIN aigc_segment s ON s.id = sv.segment_id '
            f'JOIN aigc_docs d ON d.id = s.document_id '
            f'JOIN aigc_knowledge k ON k.id = s.knowledge_id '
            f'WHERE sv.knowledge_id IN :knowledge_ids '
            f'AND sv.content_revision = s.content_revision '
            f'AND s.enabled = TRUE AND d.enabled = TRUE AND k.status = 1 '
            f'ORDER BY sv.embedding <=> CAST(:embedding AS vector) '
            f'LIMIT :limit'
        ).bindparams(bindparam('knowledge_ids', expanding=True))
        # CD-08 opt-out: HNSW indexes created by 0035 or by an earlier session still exist,
        # and the planner would otherwise use them even with ``hnsw_enabled=False``. Switch
        # off index scans for this transaction so the query below is a guaranteed exact scan;
        # restore the flag afterwards because the session may serve later queries.
        exact_scan = not self.hnsw_enabled
        if exact_scan:
            await self.db.execute(text('SET LOCAL enable_indexscan = off'))
        try:
            rows = list(await self.db.execute(statement, {
                'embedding': _literal(embedding),
                'knowledge_ids': list(knowledge_ids),
                'limit': limit,
            }))
        finally:
            if exact_scan:
                await self.db.execute(text('SET LOCAL enable_indexscan = on'))
        return [
            VectorHit(
                segment_id=row.segment_id,
                knowledge_id=row.knowledge_id,
                knowledge_name=row.knowledge_name,
                document_id=row.document_id,
                document_name=row.document_name,
                segment_name=row.name,
                position=row.position or 0,
                content=row.content,
                content_revision=row.content_revision,
                score=float(row.score),
            )
            for row in rows
        ]

    # -- helpers ---------------------------------------------------------------------

    def _table(self) -> str:
        name = self.generation.collection or ''
        if not _TABLE_NAME.match(name):
            raise ValueError(f'Invalid vector collection name: {name!r}')
        return name

    async def _ensure_collection(self) -> None:
        dimension = int(self.generation.dimension)
        await self.db.execute(text(
            f'CREATE TABLE IF NOT EXISTS {self._table()} ('
            'segment_id VARCHAR(50) PRIMARY KEY, '
            'knowledge_id VARCHAR(50) NOT NULL, '
            'document_id VARCHAR(50) NOT NULL, '
            'content_revision INTEGER NOT NULL, '
            f'embedding vector({dimension}) NOT NULL)'
        ))
        # CD-08: an HNSW cosine index turns retrieval from an exact scan into an ANN search.
        # pgvector caps HNSW at 2000 dimensions, so higher-dimension models stay on the exact
        # scan; the flag lets an operator opt out entirely. ``IF NOT EXISTS`` keeps this
        # idempotent because ``_ensure_collection`` runs on every read and write.
        if self.is_postgres and self.hnsw_enabled and 0 < dimension <= _HNSW_MAX_DIMENSION:
            await self.db.execute(text(
                f'CREATE INDEX IF NOT EXISTS {self._hnsw_index()} '
                f'ON {self._table()} USING hnsw (embedding vector_cosine_ops)'
            ))

    def _hnsw_index(self) -> str:
        return f'{self._table()}_embedding_hnsw'
