"""Keyword channel for hybrid retrieval and the revision-consistent search mirror.

``aigc_segment_search`` mirrors each enabled segment's current text. PostgreSQL ranks it
with ``to_tsvector``/``plainto_tsquery``; everywhere else (the SQLite integration tests) a
deterministic lexical adapter scores the same rows in Python. The SQLite path is *not* a
PostgreSQL full-text measurement and is labelled as such in hit metadata.

Authorization is applied inside the SQL query that produces candidates (knowledge base
organization, status, visibility/department predicate and document/segment enabled state),
so the fused result never contains a row the caller could not read. There is no
post-retrieval filtering step.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.data_scope import visible_predicate
from app.auth.principal import Principal
from app.knowledge.entities import (
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeSegment,
    SegmentSearch,
)

PG_ENGINE = 'postgresql-tsvector'
LEXICAL_ENGINE = 'sqlite-lexical'

_WORD = re.compile(r'[a-z0-9_]+')
_CJK = re.compile(r'[㐀-鿿豈-﫿]')


@dataclass(frozen=True)
class KeywordHit:
    segment_id: str
    knowledge_id: str
    knowledge_name: str
    document_id: str
    document_name: str
    segment_name: str | None
    content: str
    content_revision: int
    position: int
    score: float


@dataclass(frozen=True)
class KeywordResult:
    hits: list[KeywordHit]
    engine: str


def _dialect(db: AsyncSession) -> str:
    bind = db.get_bind()
    return bind.dialect.name if bind is not None else ''


def _tokens(text: str) -> list[str]:
    return _WORD.findall((text or '').lower())


def lexical_score(query: str, text: str) -> float:
    """Deterministic, dependency-free score used only when PostgreSQL FTS is absent.

    ASCII words are counted by occurrence; CJK queries fall back to per-character
    occurrence because there is no tokenizer in the standard library. Ties are broken by
    segment id at the call site, so the ordering is reproducible across runs.
    """
    lowered = (text or '').lower()
    words = _tokens(query)
    hits = 0.0
    units = 0
    counts: dict[str, int] = {}
    for word in _tokens(text):
        counts[word] = counts.get(word, 0) + 1
    for word in words:
        units += 1
        hits += counts.get(word, 0)
    for character in _CJK.findall(query):
        units += 1
        hits += lowered.count(character)
    if units == 0:
        return 0.0
    return hits / units


async def sync_document_search(db: AsyncSession, document_id: str) -> None:
    """Replace the keyword mirror for one document with its currently enabled segments.

    Called after segment creation/edits and after a reparse. It never touches index
    generations: ``enqueue_index`` remains the only path that builds/activates vectors.
    """
    await db.execute(delete(SegmentSearch).where(
        SegmentSearch.document_id == document_id,
    ))
    segments = list(await db.scalars(select(KnowledgeSegment).where(
        KnowledgeSegment.document_id == document_id,
        KnowledgeSegment.enabled.is_(True),
    ).order_by(KnowledgeSegment.position, KnowledgeSegment.id)))
    for segment in segments:
        db.add(SegmentSearch(
            organization_id=segment.organization_id,
            segment_id=segment.id,
            knowledge_id=segment.knowledge_id,
            document_id=segment.document_id,
            content_revision=segment.content_revision or 1,
            search_text=segment.content,
            creator=segment.creator,
            updater=segment.updater,
        ))
    await db.flush()


async def delete_document_search(db: AsyncSession, document_id: str) -> None:
    await db.execute(delete(SegmentSearch).where(
        SegmentSearch.document_id == document_id,
    ))


async def delete_knowledge_search(db: AsyncSession, knowledge_id: str) -> None:
    await db.execute(delete(SegmentSearch).where(
        SegmentSearch.knowledge_id == knowledge_id,
    ))


async def keyword_search(
    db: AsyncSession, principal: Principal, knowledge_ids: list[str], query: str,
    limit: int,
) -> KeywordResult:
    """Authorized keyword candidates for one query.

    Any database error propagates: the caller decides whether the profile may degrade
    (HYBRID_DEGRADED) or must fail (HYBRID_REQUIRED).
    """
    dialect = _dialect(db)
    engine = PG_ENGINE if dialect == 'postgresql' else LEXICAL_ENGINE
    allowed = await visible_predicate(
        db, KnowledgeBase, principal, 'read', kind='knowledge',
    )
    base = (
        select(SegmentSearch, KnowledgeSegment, KnowledgeDocument, KnowledgeBase)
        .join(KnowledgeSegment, KnowledgeSegment.id == SegmentSearch.segment_id)
        .join(KnowledgeDocument, KnowledgeDocument.id == SegmentSearch.document_id)
        .join(KnowledgeBase, KnowledgeBase.id == SegmentSearch.knowledge_id)
        .where(
            KnowledgeBase.organization_id == principal.organization_id,
            KnowledgeBase.status == 1,
            KnowledgeDocument.organization_id == principal.organization_id,
            KnowledgeDocument.enabled.is_(True),
            KnowledgeSegment.enabled.is_(True),
            SegmentSearch.content_revision == KnowledgeSegment.content_revision,
            allowed,
        )
    )
    if knowledge_ids:
        base = base.where(KnowledgeBase.id.in_(knowledge_ids))

    if dialect == 'postgresql':
        document = func.to_tsvector('simple', SegmentSearch.search_text)
        tsquery = func.plainto_tsquery('simple', query)
        rank = func.ts_rank_cd(document, tsquery)
        rows = list(await db.execute(
            base.add_columns(rank.label('rank'))
            .where(document.op('@@')(tsquery))
            .order_by(rank.desc(), SegmentSearch.segment_id)
            .limit(limit)
        ))
        hits = [
            _hit(search, segment, doc, knowledge, float(score))
            for search, segment, doc, knowledge, score in rows
            if float(score) > 0
        ]
        return KeywordResult(hits=hits, engine=engine)

    rows = list(await db.execute(
        base.order_by(SegmentSearch.segment_id).limit(max(200, limit * 20))
    ))
    scored = [
        (_hit(search, segment, doc, knowledge, lexical_score(query, search.search_text)),
         search.segment_id)
        for search, segment, doc, knowledge in rows
    ]
    hits = [hit for hit, _ in sorted(
        (item for item in scored if item[0].score > 0),
        key=lambda item: (-item[0].score, item[1]),
    )]
    return KeywordResult(hits=hits[:limit], engine=engine)


def _hit(search, segment, document, knowledge, score: float) -> KeywordHit:
    return KeywordHit(
        segment_id=search.segment_id,
        knowledge_id=search.knowledge_id,
        knowledge_name=knowledge.name,
        document_id=search.document_id,
        document_name=document.name,
        segment_name=segment.name,
        content=segment.content,
        content_revision=search.content_revision,
        position=segment.position or 0,
        score=score,
    )


def rrf_scores(
    vector_ids: list[str], keyword_ids: list[str], rrf_k: int,
) -> dict[str, dict[str, float | int]]:
    """Reciprocal rank fusion keyed by segment id.

    ``1 / (k + rank)`` with one-based ranks is deterministic: the same two channel
    orderings always produce the same fused ordering, ties broken by segment id.
    """
    scores: dict[str, dict[str, float | int]] = {}
    for channel, ids in (('vector', vector_ids), ('keyword', keyword_ids)):
        for rank, segment_id in enumerate(ids, 1):
            entry = scores.setdefault(segment_id, {'rrf': 0.0})
            entry['rrf'] = float(entry['rrf']) + 1.0 / (rrf_k + rank)
            entry[f'{channel}Rank'] = rank
    return scores
