"""Chunking strategies turning a parsed document into embeddable segments.

``TEXT`` is a sliding window over each block; ``MARKDOWN`` keeps heading sections together;
``QA`` keeps each question/answer pair intact. Segments carry ``content_revision=1`` so an
edit can bump the revision and immediately invalidate any stored vector.
"""

import json
from dataclasses import dataclass, field

from app.knowledge.entities import KnowledgeDocument, KnowledgeSegment
from app.knowledge.parsers import ParsedBlock, ParsedDocument


@dataclass(frozen=True)
class SegmentSnapshot:
    text: str
    content_revision: int = 1
    source: dict = field(default_factory=dict)


def make_segment(
    document: KnowledgeDocument, chunk: SegmentSnapshot, position: int, *,
    organization_id: str, actor: str,
) -> KnowledgeSegment:
    first_line = chunk.text.strip().splitlines()[0] if chunk.text.strip() else ''
    return KnowledgeSegment(
        organization_id=organization_id,
        knowledge_id=document.knowledge_id,
        document_id=document.id,
        name=first_line[:200] or None,
        content=chunk.text,
        position=position,
        enabled=True,
        content_revision=chunk.content_revision,
        index_hash=None,
        status=0,
        source=json.dumps(chunk.source, ensure_ascii=False),
        creator=actor,
        updater=actor,
    )


def _window(block: ParsedBlock, chunk_size: int, overlap: int) -> list[SegmentSnapshot]:
    text = block.text
    if len(text) <= chunk_size:
        return [SegmentSnapshot(text, 1, dict(block.source))]
    step = max(1, chunk_size - overlap)
    chunks: list[SegmentSnapshot] = []
    start = 0
    while start < len(text):
        piece = text[start:start + chunk_size]
        if piece.strip():
            chunks.append(SegmentSnapshot(piece, 1, dict(block.source)))
        if start + chunk_size >= len(text):
            break
        start += step
    return chunks


def _text(parsed: ParsedDocument, chunk_size: int, overlap: int) -> list[SegmentSnapshot]:
    chunks: list[SegmentSnapshot] = []
    for block in parsed.blocks:
        chunks.extend(_window(block, chunk_size, overlap))
    return chunks


def _markdown(parsed: ParsedDocument, chunk_size: int, overlap: int) -> list[SegmentSnapshot]:
    sections: list[tuple[dict, list[str]]] = []
    source: dict = {}
    lines: list[str] = []
    for block in parsed.blocks:
        if block.text.lstrip().startswith('#'):
            if lines:
                sections.append((source, lines))
            source, lines = dict(block.source), [block.text]
        else:
            lines.append(block.text)
    if lines:
        sections.append((source, lines))

    chunks: list[SegmentSnapshot] = []
    for section_source, section_lines in sections:
        text = '\n\n'.join(section_lines)
        if len(text) <= chunk_size:
            chunks.append(SegmentSnapshot(text, 1, dict(section_source)))
        else:
            chunks.extend(_window(ParsedBlock(text, section_source), chunk_size, overlap))
    return chunks


def _qa(parsed: ParsedDocument, chunk_size: int, overlap: int) -> list[SegmentSnapshot]:
    pairs: list[list[ParsedBlock]] = []
    for block in parsed.blocks:
        if block.text.lstrip().upper().startswith('Q:') and pairs:
            pairs.append([block])
        elif pairs:
            pairs[-1].append(block)
        else:
            pairs.append([block])
    return [
        SegmentSnapshot(
            '\n'.join(block.text for block in pair),
            1,
            {'qa': True, **pair[0].source},
        )
        for pair in pairs
        if any(block.text.strip() for block in pair)
    ]


def chunk_document(
    parsed: ParsedDocument, *, strategy: str = 'TEXT', chunk_size: int = 800, overlap: int = 100,
) -> list[SegmentSnapshot]:
    strategy = (strategy or 'TEXT').strip().upper()
    chunk_size = max(1, int(chunk_size))
    overlap = max(0, min(int(overlap), chunk_size - 1))
    if strategy == 'MARKDOWN':
        return _markdown(parsed, chunk_size, overlap)
    if strategy == 'QA':
        return _qa(parsed, chunk_size, overlap)
    return _text(parsed, chunk_size, overlap)
