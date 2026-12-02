"""Knowledge bases, documents, parsing/indexing and segment lifecycle.

All knowledge access goes through the same policy entry point as agents
(``authorize`` on the ``knowledge`` resource). Segment edits bump ``content_revision`` and
clear the stored vector hash in the same transaction, so an edited or disabled segment
leaves recall immediately; document disable/delete is likewise effective immediately.
Vectorization itself is a later task: indexing here parses and chunks for real, then marks
documents ``pending`` instead of pretending embeddings exist.
"""

from __future__ import annotations

import json

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.files.entities import StoredFile
from app.files.s3 import S3Storage
from app.files.storage import LocalStorage
from app.knowledge.docling import parse_stored_document
from app.knowledge.entities import KnowledgeBase, KnowledgeDocument, KnowledgeSegment
from app.knowledge.indexing import enqueue_index
from app.knowledge.parsers import ParsedDocument, ParseOptions, parse_content
from app.knowledge.schemas import (
    DocumentDTO,
    DocumentInput,
    IndexInput,
    KnowledgeDTO,
    KnowledgeInput,
    PreviewInput,
    SegmentDTO,
    SegmentInput,
)
from app.knowledge.segments import SegmentSnapshot, chunk_document
from app.settings import Settings

VISIBILITIES = frozenset({'PRIVATE', 'ORG'})
EMBED_STATUSES = ('pending', 'running', 'completed', 'failed')


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _config_text(value) -> str:
    if value is None:
        return '{}'
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError as exc:
        raise PlatformError('COMMON_400', 'ingestionConfig 必须是 JSON 对象') from exc
    if not isinstance(parsed, dict):
        raise PlatformError('COMMON_400', 'ingestionConfig 必须是 JSON 对象')
    return json.dumps(parsed, ensure_ascii=False)


class KnowledgeService:
    def __init__(self, settings: Settings, storage: LocalStorage | S3Storage):
        self.settings = settings
        self.storage = storage

    # -- knowledge bases -------------------------------------------------------------

    def dto(self, row: KnowledgeBase) -> KnowledgeDTO:
        return KnowledgeDTO(
            id=row.id,
            name=row.name,
            description=row.description,
            cover_url=row.cover_url,
            tags=row.tags,
            vector_store_id=row.vector_store_id,
            vector_model_id=row.vector_model_id,
            max_results=row.max_results if row.max_results is not None else 5,
            min_score=row.min_score if row.min_score is not None else 0.0,
            visibility=row.visibility,
            status=row.status,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def _scoped(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
    ) -> KnowledgeBase:
        row = await db.scalar(select(KnowledgeBase).where(
            KnowledgeBase.id == knowledge_id,
            KnowledgeBase.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '知识库不存在', 404)
        return row

    async def load_visible(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
    ) -> KnowledgeBase:
        _user(principal)
        row = await self._scoped(db, principal, knowledge_id)
        await authorize(db, principal, 'read', ResourceRef('knowledge', row.id))
        return row

    async def load_owned(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
    ) -> KnowledgeBase:
        _user(principal)
        row = await self._scoped(db, principal, knowledge_id)
        await authorize(db, principal, 'update', ResourceRef('knowledge', row.id))
        return row

    async def list(self, db: AsyncSession, principal: Principal) -> list[KnowledgeBase]:
        user_id = _user(principal)
        rows = await db.scalars(select(KnowledgeBase).where(
            KnowledgeBase.organization_id == principal.organization_id,
            (KnowledgeBase.owner_id == user_id) | (KnowledgeBase.visibility == 'ORG'),
        ).order_by(KnowledgeBase.create_time.desc(), KnowledgeBase.id))
        return list(rows)

    def _validated(self, body: KnowledgeInput, current: KnowledgeBase | None) -> dict:
        values = body.model_dump(exclude_unset=True, by_alias=False)
        name = values.get('name', current.name if current else None)
        if not name or not str(name).strip():
            raise PlatformError('COMMON_400', '知识库名称不能为空', 400)
        if 'visibility' in values:
            visibility = str(values['visibility'] or '').strip().upper()
            if visibility not in VISIBILITIES:
                raise PlatformError('COMMON_400', f'未知可见范围 {visibility}', 400)
            values['visibility'] = visibility
        return values

    async def create(
        self, db: AsyncSession, principal: Principal, body: KnowledgeInput,
    ) -> KnowledgeBase:
        owner_id = _user(principal)
        values = self._validated(body, None)
        row = KnowledgeBase(
            organization_id=principal.organization_id, owner_id=owner_id,
            creator=principal.subject_id, updater=principal.subject_id,
        )
        for key, value in values.items():
            setattr(row, key, value)
        db.add(row)
        await db.flush()
        return row

    async def update(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
        body: KnowledgeInput,
    ) -> KnowledgeBase:
        row = await self.load_owned(db, principal, knowledge_id)
        for key, value in self._validated(body, row).items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete(self, db: AsyncSession, principal: Principal, knowledge_id: str) -> bool:
        row = await self.load_owned(db, principal, knowledge_id)
        await db.execute(delete(KnowledgeSegment).where(
            KnowledgeSegment.knowledge_id == row.id,
        ))
        await db.execute(delete(KnowledgeDocument).where(
            KnowledgeDocument.knowledge_id == row.id,
        ))
        await db.delete(row)
        await db.flush()
        return True

    # -- documents -------------------------------------------------------------------

    def doc_dto(self, row: KnowledgeDocument) -> DocumentDTO:
        return DocumentDTO(
            id=row.id,
            knowledge_id=row.knowledge_id,
            name=row.name,
            type=row.type,
            ext=row.ext,
            size=row.size or 0,
            url=row.url,
            pdf_url=row.pdf_url,
            oss_id=row.oss_id,
            parent_id=row.parent_id,
            content=row.content,
            enabled=bool(row.enabled),
            ingestion_config=row.ingestion_config or '{}',
            embed_status=row.embed_status or 'pending',
            embed_error=row.embed_error,
            embed_start_time=row.embed_start_time,
            embed_end_time=row.embed_end_time,
            indexing_status=row.indexing_status or 0,
            char_count=row.char_count or 0,
            segment_count=row.segment_count or 0,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def list_docs(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
    ) -> list[KnowledgeDocument]:
        await self.load_visible(db, principal, knowledge_id)
        rows = await db.scalars(select(KnowledgeDocument).where(
            KnowledgeDocument.knowledge_id == knowledge_id,
            KnowledgeDocument.organization_id == principal.organization_id,
        ).order_by(KnowledgeDocument.create_time.desc(), KnowledgeDocument.id))
        return list(rows)

    async def _doc(
        self, db: AsyncSession, principal: Principal, knowledge_id: str | None,
        doc_id: str, *, write: bool,
    ) -> KnowledgeDocument:
        _user(principal)
        query = select(KnowledgeDocument).where(
            KnowledgeDocument.id == doc_id,
            KnowledgeDocument.organization_id == principal.organization_id,
        )
        if knowledge_id:
            query = query.where(KnowledgeDocument.knowledge_id == knowledge_id)
        row = await db.scalar(query)
        if row is None:
            raise PlatformError('COMMON_404', '文档不存在', 404)
        if write:
            await self.load_owned(db, principal, row.knowledge_id)
        else:
            await self.load_visible(db, principal, row.knowledge_id)
        return row

    async def get_doc(
        self, db: AsyncSession, principal: Principal, knowledge_id: str | None,
        doc_id: str,
    ) -> KnowledgeDocument:
        return await self._doc(db, principal, knowledge_id, doc_id, write=False)

    async def create_document(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
        body: DocumentInput, *, oss_id: str | None = None, size: int = 0,
        ext: str | None = None,
    ) -> KnowledgeDocument:
        await self.load_owned(db, principal, knowledge_id)
        name = (body.name or '').strip() or 'document'
        row = KnowledgeDocument(
            organization_id=principal.organization_id,
            knowledge_id=knowledge_id,
            owner_id=principal.user_id,
            oss_id=oss_id,
            parent_id=body.parent_id,
            name=name[:500],
            type=(body.type or ('TEXT' if body.content else ext or 'FILE'))[:50],
            ext=ext,
            size=size,
            url=body.url,
            pdf_url=body.pdf_url,
            content=body.content,
            enabled=True if body.enabled is None else body.enabled,
            ingestion_config=_config_text(body.ingestion_config),
            embed_status='pending',
            indexing_status=0,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return row

    async def update_document(
        self, db: AsyncSession, principal: Principal, knowledge_id: str | None,
        doc_id: str, body: DocumentInput,
    ) -> KnowledgeDocument:
        row = await self._doc(db, principal, knowledge_id, doc_id, write=True)
        values = body.model_dump(exclude_unset=True, by_alias=False)
        values.pop('knowledge_id', None)
        if 'ingestion_config' in values:
            values['ingestion_config'] = _config_text(values['ingestion_config'])
        if 'name' in values and values['name'] is not None:
            values['name'] = str(values['name']).strip()[:500] or row.name
        for key, value in values.items():
            setattr(row, key, value)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete_document(
        self, db: AsyncSession, principal: Principal, knowledge_id: str | None,
        doc_id: str,
    ) -> bool:
        row = await self._doc(db, principal, knowledge_id, doc_id, write=True)
        await db.execute(delete(KnowledgeSegment).where(
            KnowledgeSegment.document_id == row.id,
        ))
        await db.delete(row)
        await db.flush()
        return True

    # -- parsing and indexing --------------------------------------------------------

    async def _parsed(
        self, db: AsyncSession, doc: KnowledgeDocument, options: ParseOptions,
    ) -> ParsedDocument:
        if doc.oss_id:
            stored = await db.get(StoredFile, doc.oss_id)
            if stored is None or stored.revoked_at is not None:
                raise PlatformError('DOC_PARSE_FAILED', '文档文件不存在')
            return await parse_stored_document(
                self.settings,
                self.storage,
                object_key=stored.object_key,
                filename=stored.original_filename or doc.name,
                options=options,
            )
        if doc.content and doc.content.strip():
            return parse_content(doc.content, title=doc.name)
        raise PlatformError('DOC_PARSE_FAILED', '文档没有可解析的内容')

    async def _selected_docs(
        self, db: AsyncSession, knowledge_id: str, docs_ids: list[str],
    ) -> list[KnowledgeDocument]:
        query = select(KnowledgeDocument).where(
            KnowledgeDocument.knowledge_id == knowledge_id,
        ).order_by(KnowledgeDocument.create_time, KnowledgeDocument.id)
        if docs_ids:
            query = query.where(KnowledgeDocument.id.in_(docs_ids))
        else:
            query = query.where(KnowledgeDocument.enabled.is_(True))
        return list(await db.scalars(query))

    async def index(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, body: IndexInput,
    ) -> dict:
        knowledge = await self.load_owned(db, principal, knowledge_id)
        docs = await self._selected_docs(db, knowledge_id, body.docs_ids)
        options = ParseOptions(chunk_size=body.chunk_size, overlap=body.overlap_size)
        submitted = failed = segment_total = 0
        job_ids: list[str] = []
        now = now_ms()
        for doc in docs:
            doc.embed_start_time = now
            doc.embed_end_time = None
            try:
                parsed = await self._parsed(db, doc, options)
                chunks = chunk_document(
                    parsed, strategy=body.strategy,
                    chunk_size=body.chunk_size, overlap=body.overlap_size,
                )
            except PlatformError as exc:
                failed += 1
                doc.embed_status = 'failed'
                doc.embed_error = exc.message
                doc.indexing_status = 0
                doc.segment_count = 0
                doc.char_count = 0
                await db.execute(delete(KnowledgeSegment).where(
                    KnowledgeSegment.document_id == doc.id,
                ))
                continue

            await db.execute(delete(KnowledgeSegment).where(
                KnowledgeSegment.document_id == doc.id,
            ))
            for position, chunk in enumerate(chunks):
                db.add(self._make_segment(doc, principal, chunk, position))
            doc.embed_status = 'pending'
            doc.embed_error = None
            doc.indexing_status = 0
            doc.segment_count = len(chunks)
            doc.char_count = sum(len(chunk.text) for chunk in chunks)
            doc.updater = principal.subject_id
            if knowledge.vector_model_id:
                # Embedding is a durable, recoverable job; the row is created in this
                # transaction and dispatched only after it commits.
                try:
                    ref = await enqueue_index(db, principal, doc.id)
                except PlatformError as exc:
                    failed += 1
                    doc.embed_status = 'failed'
                    doc.embed_error = exc.message
                    doc.embed_end_time = now
                    continue
                job_ids.append(ref.job_id)
            submitted += 1
            segment_total += len(chunks)
        await db.flush()
        if submitted == 0 and failed:
            task_status = 'FAILED'
        elif submitted:
            task_status = 'PENDING'
        else:
            task_status = 'COMPLETED'
        return {
            'knowledgeId': knowledge_id,
            'docsCount': len(docs),
            'submittedCount': submitted,
            'failedCount': failed,
            'segmentCount': segment_total,
            'taskStatus': task_status,
            'jobIds': job_ids,
        }

    def _make_segment(
        self, doc: KnowledgeDocument, principal: Principal, chunk: SegmentSnapshot,
        position: int,
    ) -> KnowledgeSegment:
        first_line = chunk.text.strip().splitlines()[0] if chunk.text.strip() else ''
        return KnowledgeSegment(
            organization_id=principal.organization_id,
            knowledge_id=doc.knowledge_id,
            document_id=doc.id,
            name=first_line[:200] or None,
            content=chunk.text,
            position=position,
            enabled=True,
            content_revision=chunk.content_revision,
            index_hash=None,
            status=0,
            source=json.dumps(chunk.source, ensure_ascii=False),
            creator=principal.subject_id,
            updater=principal.subject_id,
        )

    async def preview(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, body: PreviewInput,
    ) -> dict:
        await self.load_visible(db, principal, knowledge_id)
        docs = await self._selected_docs(db, knowledge_id, body.docs_ids)
        options = ParseOptions(chunk_size=body.chunk_size, overlap=body.overlap_size)
        previews = []
        for doc in docs:
            parsed = await self._parsed(db, doc, options)
            chunks = chunk_document(
                parsed, strategy=body.strategy,
                chunk_size=body.chunk_size, overlap=body.overlap_size,
            )
            sections = [
                block.text.splitlines()[0][:200] for block in parsed.blocks
                if block.text.strip()
            ]
            previews.append({
                'docsId': doc.id,
                'title': parsed.title,
                'parserName': parsed.parser_name,
                'chunkCount': len(chunks),
                'chunks': [
                    chunk.text for chunk in (
                        chunks[:body.chunk_limit] if body.chunk_limit else chunks
                    )
                ],
                'contentLength': sum(len(chunk.text) for chunk in chunks),
                'sectionCount': len(sections),
                'sections': sections[:body.section_limit] if body.section_limit else sections,
            })
        return {
            'knowledgeId': knowledge_id,
            'docsCount': len(previews),
            'docs': previews,
        }

    async def index_status(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
        docs_ids: list[str] | None = None,
    ) -> dict:
        await self.load_visible(db, principal, knowledge_id)
        docs = await self._selected_docs(db, knowledge_id, docs_ids or [])
        counts = {status: 0 for status in EMBED_STATUSES}
        details = []
        for doc in docs:
            status = doc.embed_status or 'pending'
            counts[status] = counts.get(status, 0) + 1
            details.append({
                'docsId': doc.id,
                'name': doc.name,
                'ext': doc.ext,
                'embedStatus': status,
                'embedError': doc.embed_error,
                'embedStartTime': doc.embed_start_time,
                'embedEndTime': doc.embed_end_time,
                'indexingStatus': doc.indexing_status or 0,
                'segmentCount': doc.segment_count or 0,
                'charCount': doc.char_count or 0,
                'costMs': (
                    doc.embed_end_time - doc.embed_start_time
                    if doc.embed_end_time and doc.embed_start_time else None
                ),
                'updateTime': doc.update_time,
            })
        total = len(docs)
        progress = int(counts['completed'] * 100 / total) if total else 0
        return {
            'knowledgeId': knowledge_id,
            'docsCount': total,
            'completedCount': counts['completed'],
            'pendingCount': counts['pending'],
            'runningCount': counts['running'],
            'failedCount': counts['failed'],
            'finished': total > 0 and counts['pending'] == 0 and counts['running'] == 0,
            'progressPercent': progress,
            'docs': details,
        }

    # -- segments --------------------------------------------------------------------

    def segment_dto(self, row: KnowledgeSegment) -> SegmentDTO:
        return SegmentDTO(
            id=row.id,
            knowledge_id=row.knowledge_id,
            docs_id=row.document_id,
            name=row.name,
            content=row.content,
            position=row.position or 0,
            enabled=bool(row.enabled),
            content_revision=row.content_revision or 1,
            index_hash=row.index_hash,
            status=row.status or 0,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def segments(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
        docs_id: str | None,
    ) -> list[KnowledgeSegment]:
        await self.load_visible(db, principal, knowledge_id)
        query = select(KnowledgeSegment).where(
            KnowledgeSegment.knowledge_id == knowledge_id,
            KnowledgeSegment.organization_id == principal.organization_id,
        )
        if docs_id:
            query = query.where(KnowledgeSegment.document_id == docs_id)
        rows = await db.scalars(query.order_by(
            KnowledgeSegment.document_id, KnowledgeSegment.position, KnowledgeSegment.id,
        ))
        return list(rows)

    async def _segment(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, segment_id: str,
        *, write: bool,
    ) -> KnowledgeSegment:
        if write:
            await self.load_owned(db, principal, knowledge_id)
        else:
            await self.load_visible(db, principal, knowledge_id)
        row = await db.scalar(select(KnowledgeSegment).where(
            KnowledgeSegment.id == segment_id,
            KnowledgeSegment.knowledge_id == knowledge_id,
            KnowledgeSegment.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '分段不存在', 404)
        return row

    async def _invalidate_document(self, db: AsyncSession, doc_id: str) -> None:
        doc = await db.get(KnowledgeDocument, doc_id)
        if doc is None:
            return
        doc.embed_status = 'pending'
        doc.embed_error = None
        doc.embed_end_time = None
        doc.indexing_status = 0
        doc.segment_count = await db.scalar(select(func.count()).select_from(
            KnowledgeSegment,
        ).where(KnowledgeSegment.document_id == doc_id)) or 0

    async def update_segment(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, segment_id: str,
        body: SegmentInput,
    ) -> KnowledgeSegment:
        row = await self._segment(db, principal, knowledge_id, segment_id, write=True)
        values = body.model_dump(exclude_unset=True, by_alias=False)
        changed = False
        if values.get('content') is not None and values['content'] != row.content:
            row.content = values['content']
            row.content_revision = (row.content_revision or 1) + 1
            row.index_hash = None
            row.status = 0
            changed = True
        if values.get('name') is not None:
            row.name = str(values['name'])[:200] or None
        if values.get('position') is not None:
            row.position = values['position']
        if values.get('enabled') is not None:
            row.enabled = values['enabled']
        row.updater = principal.subject_id
        if changed:
            await self._invalidate_document(db, row.document_id)
        await db.flush()
        return row

    async def set_segment_enabled(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, segment_id: str,
        enabled: bool,
    ) -> bool:
        row = await self._segment(db, principal, knowledge_id, segment_id, write=True)
        row.enabled = enabled
        row.updater = principal.subject_id
        await db.flush()
        return True

    async def reindex_segment(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, segment_id: str,
    ) -> bool:
        row = await self._segment(db, principal, knowledge_id, segment_id, write=True)
        row.index_hash = None
        row.status = 0
        row.updater = principal.subject_id
        await self._invalidate_document(db, row.document_id)
        await db.flush()
        return True

    async def delete_segment(
        self, db: AsyncSession, principal: Principal, knowledge_id: str, segment_id: str,
    ) -> bool:
        row = await self._segment(db, principal, knowledge_id, segment_id, write=True)
        document_id = row.document_id
        await db.delete(row)
        await db.flush()
        await self._invalidate_document(db, document_id)
        await db.flush()
        return True

    async def delete_segments(
        self, db: AsyncSession, principal: Principal, knowledge_id: str,
        segment_ids: list[str],
    ) -> bool:
        await self.load_owned(db, principal, knowledge_id)
        if not segment_ids:
            return True
        rows = list(await db.scalars(select(KnowledgeSegment).where(
            KnowledgeSegment.knowledge_id == knowledge_id,
            KnowledgeSegment.organization_id == principal.organization_id,
            KnowledgeSegment.id.in_(segment_ids),
        )))
        document_ids = {row.document_id for row in rows}
        if rows:
            await db.execute(delete(KnowledgeSegment).where(
                KnowledgeSegment.id.in_([row.id for row in rows]),
            ))
        for document_id in document_ids:
            await self._invalidate_document(db, document_id)
        await db.flush()
        return True
