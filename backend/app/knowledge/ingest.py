"""Parser/OCR profile selection, fingerprinting and dirty-document reconciliation.

A document stores ``parserProfile``/``ocrProfile`` in its existing ``ingestion_config``
JSON. The desired parser+embedding fingerprint is hashed into ``parser_fingerprint``;
``last_parsed_fingerprint`` records what actually produced the current segments. When the
two differ the document is dirty and reconciliation queues ``knowledge.reparse``.

The parse path is deliberately fail-loud: a configured parser that cannot run, an OCR
service that fails, or a document with no text after OCR all surface as ``FAILED`` with a
reason. There is no empty-text success and no silent fallback between engines.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.jobs.entities import Job
from app.knowledge.docling import materialize_stored_object, parse_local_file
from app.knowledge.entities import KnowledgeBase, KnowledgeDocument
from app.knowledge.local_docling import LOCAL_DOCLING_VERSION, parse_local_docling
from app.knowledge.mineru import MINERU_VERSION, parse_mineru
from app.knowledge.ocr import OCR_PROFILES, OCR_VERSION, run_ocr
from app.knowledge.parsers import (
    PARSER_VERSION,
    ParsedDocument,
    ParseOptions,
    parse_content,
)
from app.settings import Settings

PARSER_PROFILES = frozenset({'BUILTIN', 'DOCLING', 'AUTO', 'LOCAL_DOCLING', 'MINERU'})
REPARSE_JOB_KIND = 'knowledge.reparse'
DEFAULT_CHUNK_SIZE = 800
DEFAULT_CHUNK_OVERLAP = 100
DEFAULT_CHUNK_STRATEGY = 'TEXT'
# Codes that mean "the file has no extractable text layer", the only case where OCR is
# attempted. Credential, timeout and malformed-response failures are never OCR triggers.
_NO_TEXT_CODES = frozenset({'DOC_NO_TEXT', 'DOC_PARSE_UNSUPPORTED'})


@dataclass(frozen=True)
class IngestProfile:
    parser_profile: str
    ocr_profile: str

    @property
    def uses_ocr(self) -> bool:
        return self.ocr_profile != 'NONE'


@dataclass(frozen=True)
class ParseOutcome:
    parsed: ParsedDocument
    profile: IngestProfile
    fingerprint: str
    ocr_engine: str | None = None
    warnings: list[str] = field(default_factory=list)


def _config_dict(ingestion_config: str | None) -> dict:
    if not ingestion_config or not str(ingestion_config).strip():
        return {}
    try:
        payload = json.loads(ingestion_config)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_profile(
    ingestion_config: str | None, settings: Settings,
) -> IngestProfile:
    payload = _config_dict(ingestion_config)
    parser = str(
        payload.get('parserProfile') or settings.document_parser or 'BUILTIN',
    ).strip().upper()
    ocr = str(payload.get('ocrProfile') or 'NONE').strip().upper()
    if parser not in PARSER_PROFILES:
        raise PlatformError(
            'DOC_PARSER_UNSUPPORTED', f'不支持的文档解析配置：{parser}', 400,
        )
    if ocr not in OCR_PROFILES:
        raise PlatformError(
            'DOC_OCR_PROFILE_UNSUPPORTED', f'不支持的 OCR 配置：{ocr}', 400,
        )
    return IngestProfile(parser_profile=parser, ocr_profile=ocr)


def write_profile(
    ingestion_config: str | None, profile: IngestProfile,
) -> str:
    payload = _config_dict(ingestion_config)
    payload['parserProfile'] = profile.parser_profile
    payload['ocrProfile'] = profile.ocr_profile
    return json.dumps(payload, ensure_ascii=False)


def chunk_options(
    ingestion_config: str | None,
) -> tuple[int, int, str]:
    """Chunking settings used by a reparse; invalid stored values fall back to defaults."""
    payload = _config_dict(ingestion_config)

    def _int(value, default: int, low: int, high: int) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            return default
        return value

    strategy = str(payload.get('strategy') or DEFAULT_CHUNK_STRATEGY).strip().upper()
    if strategy not in {'TEXT', 'MARKDOWN', 'QA'}:
        strategy = DEFAULT_CHUNK_STRATEGY
    return (
        _int(payload.get('chunkSize'), DEFAULT_CHUNK_SIZE, 1, 8000),
        _int(payload.get('overlapSize'), DEFAULT_CHUNK_OVERLAP, 0, 4000),
        strategy,
    )


def write_ingest_settings(
    ingestion_config: str | None, profile: IngestProfile, *,
    chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: int = DEFAULT_CHUNK_OVERLAP,
    strategy: str = DEFAULT_CHUNK_STRATEGY,
) -> str:
    """Persist the profile and chunk settings a reparse must reuse."""
    payload = _config_dict(ingestion_config)
    payload['parserProfile'] = profile.parser_profile
    payload['ocrProfile'] = profile.ocr_profile
    payload['chunkSize'] = chunk_size
    payload['overlapSize'] = overlap
    payload['strategy'] = strategy
    return json.dumps(payload, ensure_ascii=False)


def fingerprint(
    settings: Settings, profile: IngestProfile, embedding_fingerprint: str = '',
) -> str:
    """Hash every input that changes parsing or the vector space.

    A parser/OCR profile change, an implementation version bump, a service URL change or
    an embedding model change all produce a different fingerprint, so the document becomes
    dirty and is reparsed (which then re-enqueues indexing through ``enqueue_index``).
    """
    payload = {
        'parser': profile.parser_profile,
        'parserVersion': PARSER_VERSION,
        'documentParser': settings.document_parser,
        'doclingUrl': settings.docling_url,
        'localDoclingUrl': settings.local_docling_url,
        'localDoclingVersion': LOCAL_DOCLING_VERSION,
        'mineruUrl': settings.mineru_url,
        'mineruVersion': MINERU_VERSION,
        'ocr': profile.ocr_profile,
        'ocrVersion': OCR_VERSION,
        'ocrUrl': settings.ocr_url,
        'remoteOcrUrl': settings.remote_ocr_url,
        'embedding': embedding_fingerprint,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode(),
    ).hexdigest()


async def parse_with_profile(
    settings: Settings, storage, *, object_key: str | None, filename: str,
    content: str | None, profile: IngestProfile,
    options: ParseOptions | None = None, client_factory=None,
) -> ParseOutcome:
    """Parse one document according to ``profile``, OCRing only when there is no text."""
    options = options or ParseOptions()
    if not object_key:
        if not content or not content.strip():
            raise PlatformError('DOC_PARSE_FAILED', '文档没有可解析的内容')
        parsed = parse_content(content, title=filename)
        return ParseOutcome(
            parsed=parsed, profile=profile,
            fingerprint=fingerprint(settings, profile),
        )

    async with materialize_stored_object(storage, object_key, filename) as path:
        data = await asyncio.to_thread(path.read_bytes)
        try:
            parsed = await _parse_file(
                settings, path, data, filename, profile, options, client_factory,
            )
        except PlatformError as exc:
            if exc.code not in _NO_TEXT_CODES or not profile.uses_ocr:
                raise
            ocr = await run_ocr(
                settings, profile=profile.ocr_profile, data=data, filename=filename,
                options=options, client_factory=client_factory,
            )
            parsed = ParsedDocument(
                title=Path(filename).stem,
                blocks=ocr.blocks,
                parser_name=f'ocr:{ocr.engine}',
                parser_version=PARSER_VERSION,
                warnings=[f'OCR_FALLBACK: {exc.code}'],
            )
            return ParseOutcome(
                parsed=parsed, profile=profile,
                fingerprint=fingerprint(settings, profile),
                ocr_engine=ocr.engine,
                warnings=list(parsed.warnings),
            )
    return ParseOutcome(
        parsed=parsed, profile=profile,
        fingerprint=fingerprint(settings, profile),
    )


async def _parse_file(
    settings: Settings, path: Path, data: bytes, filename: str,
    profile: IngestProfile, options: ParseOptions, client_factory,
) -> ParsedDocument:
    if profile.parser_profile == 'LOCAL_DOCLING':
        return await parse_local_docling(
            settings, data=data, filename=filename, options=options,
            client_factory=client_factory,
        )
    if profile.parser_profile == 'MINERU':
        return await parse_mineru(
            settings, data=data, filename=filename, options=options,
            client_factory=client_factory,
        )
    # BUILTIN/DOCLING/AUTO keep the phase-1 path (including legacy Office conversion).
    return await parse_local_file(settings, path, filename, options, client_factory)


# -- reconciliation ------------------------------------------------------------------


async def embedding_fingerprint(db: AsyncSession, knowledge: KnowledgeBase) -> str:
    if not knowledge.vector_model_id:
        return ''
    from app.models.entities import Model

    model = await db.get(Model, knowledge.vector_model_id)
    if (
        model is None
        or model.organization_id != knowledge.organization_id
        or model.type != 'EMBEDDINGS'
    ):
        return f'missing:{knowledge.vector_model_id}'
    return f'{model.provider.strip().upper()}:{model.model}'


async def desired_fingerprint(
    db: AsyncSession, settings: Settings, document: KnowledgeDocument,
    knowledge: KnowledgeBase, cache: dict[str, str] | None = None,
) -> str:
    profile = read_profile(document.ingestion_config, settings)
    embedding = ''
    if cache is not None and knowledge.id in cache:
        embedding = cache[knowledge.id]
    else:
        embedding = await embedding_fingerprint(db, knowledge)
        if cache is not None:
            cache[knowledge.id] = embedding
    return fingerprint(settings, profile, embedding)


async def dirty_documents(
    db: AsyncSession, settings: Settings, limit: int = 100,
) -> list[tuple[KnowledgeDocument, KnowledgeBase, str]]:
    """Documents whose applied parse no longer matches the desired fingerprint."""
    rows = list(await db.execute(
        select(KnowledgeDocument, KnowledgeBase)
        .join(KnowledgeBase, KnowledgeBase.id == KnowledgeDocument.knowledge_id)
        .where(
            KnowledgeDocument.enabled.is_(True),
            KnowledgeDocument.last_parsed_fingerprint.is_not(None),
        )
        .order_by(KnowledgeDocument.create_time, KnowledgeDocument.id)
        .limit(max(1, limit))
    ))
    cache: dict[str, str] = {}
    dirty: list[tuple[KnowledgeDocument, KnowledgeBase, str]] = []
    for document, knowledge in rows:
        try:
            desired = await desired_fingerprint(
                db, settings, document, knowledge, cache,
            )
        except PlatformError:
            # An invalid stored profile is still dirty; the reparse job will surface the
            # configuration error as a visible FAILED status.
            desired = document.parser_fingerprint or 'invalid-profile'
        if document.last_parsed_fingerprint != desired:
            dirty.append((document, knowledge, desired))
    return dirty


async def enqueue_dirty_reparses(
    db: AsyncSession, settings: Settings, limit: int = 100,
) -> list[str]:
    """Queue one ``knowledge.reparse`` per dirty document, skipping already-queued ones.

    The caller commits before scheduling; the job row is the durable fact.
    """
    dirty = await dirty_documents(db, settings, limit)
    if not dirty:
        return []
    existing = list(await db.scalars(select(Job).where(
        Job.kind == REPARSE_JOB_KIND,
        Job.status.in_(('queued', 'running', 'failed')),
    )))
    # A job that already ran (or is running) for the same desired fingerprint must not be
    # queued again: a permanently broken parser would otherwise churn forever. A fixed
    # configuration changes the fingerprint and therefore is queued.
    known: set[tuple[str, str]] = set()
    for job in existing:
        try:
            payload = json.loads(job.payload or '{}')
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get('documentId'):
            known.add((
                str(payload['documentId']),
                str(payload.get('fingerprint') or ''),
            ))

    jobs: list[Job] = []
    for document, _knowledge, desired in dirty:
        document.parser_fingerprint = desired
        if (document.id, desired) in known:
            continue
        job = Job(
            organization_id=document.organization_id,
            kind=REPARSE_JOB_KIND,
            status='queued',
            payload=json.dumps(
                {'documentId': document.id, 'fingerprint': desired, 'force': False},
                ensure_ascii=False,
            ),
            attempt=0,
            max_attempts=3,
            available_at=now_ms(),
            progress=0,
            creator=document.updater or document.creator,
            updater=document.updater or document.creator,
        )
        db.add(job)
        jobs.append(job)
    # The id default only fires on INSERT, so flush before reading ids back out.
    await db.flush()
    return [job.id for job in jobs]
