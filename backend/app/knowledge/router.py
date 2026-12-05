"""Knowledge base, document, indexing and segment endpoints.

Two prefixes mirror the frontend contract: ``/api/v1/aigc`` for the CRUD resources and
``/api/v1/core`` for parsing, indexing and segment operations.
"""

from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile

from app.agents.api_keys import (
    KEY_PREFIX,
    AgentApiKeyService,
    bound_agent_id,
    definition_grants,
)
from app.agents.service import resolve_agent
from app.api.errors import PlatformError, ok
from app.auth import service as auth_service
from app.auth.principal import Principal
from app.auth.router import DB, Current
from app.features.gate import require_feature
from app.files.router import read_upload
from app.files.service import UploadMetadata
from app.files.storage import file_ext
from app.knowledge.schemas import (
    DocumentInput,
    IndexInput,
    KnowledgeInput,
    PreviewInput,
    ReparseInput,
    RetrievalConfigInput,
    SegmentBatchInput,
    SegmentEnabledInput,
    SegmentInput,
)
from app.knowledge.service import KnowledgeService
from app.tenancy.context import set_context

aigc_router = APIRouter(prefix='/api/v1/aigc', tags=['knowledge'])
core_router = APIRouter(prefix='/api/v1/core', tags=['knowledge'])


async def job_principal(request: Request) -> Principal:
    """Accept either a session header or an agent API key for job status lookups.

    Authentication runs in a short session of its own so that the request session used by
    the endpoint begins its transaction *after* the tenant context is established; that
    keeps both the ORM tenant filter and PostgreSQL RLS pointed at the right organization.
    """
    header = request.headers.get('Authorization') or ''
    raw = header.strip()
    token = raw[7:].strip() if raw.lower().startswith('bearer ') else ''
    settings = request.app.state.settings
    if token.startswith(KEY_PREFIX):
        principal = await AgentApiKeyService(
            settings, request.app.state.database,
        ).authenticate_agent_key(token)
        set_context(principal.organization_id, principal.account_id or '')
        agent_id = bound_agent_id(principal)
        async with request.app.state.database.sessions() as db:
            resolved = await resolve_agent(db, principal, agent_id)
        return replace(principal, grants=definition_grants(agent_id, resolved.definition))
    async with request.app.state.database.sessions() as db:
        identity = await auth_service.authenticate(db, header, settings)
    set_context(identity.principal.organization_id, identity.principal.account_id or '')
    return identity.principal


JobCurrent = Annotated[Principal, Depends(job_principal, scope='function')]


def service(request: Request) -> KnowledgeService:
    return KnowledgeService(
        request.app.state.settings, request.app.state.file_service.storage,
    )


def _enabled(value: str | None) -> bool | None:
    if value is None or not value.strip():
        return None
    lowered = value.strip().lower()
    if lowered in {'true', '1', 'yes', 'on'}:
        return True
    if lowered in {'false', '0', 'no', 'off'}:
        return False
    raise PlatformError('COMMON_400', 'enabled 必须是布尔值', 400)


# -- knowledge bases -----------------------------------------------------------------


@aigc_router.get('/knowledges')
async def list_knowledges(db: DB, current: Current, request: Request):
    svc = service(request)
    return ok([svc.dto(row) for row in await svc.list(db, current.principal)])


@aigc_router.get('/knowledges/{knowledge_id}')
async def get_knowledge(knowledge_id: str, db: DB, current: Current, request: Request):
    svc = service(request)
    return ok(svc.dto(await svc.load_visible(db, current.principal, knowledge_id)))


@aigc_router.post('/knowledges')
async def create_knowledge(
    body: KnowledgeInput, db: DB, current: Current, request: Request,
    _feature: None = Depends(require_feature('knowledge')),
):
    await service(request).create(db, current.principal, body)
    return ok(True)


@aigc_router.put('/knowledges/{knowledge_id}')
async def update_knowledge(
    knowledge_id: str, body: KnowledgeInput, db: DB, current: Current, request: Request,
):
    await service(request).update(db, current.principal, knowledge_id, body)
    return ok(True)


@aigc_router.delete('/knowledges/{knowledge_id}')
async def delete_knowledge(
    knowledge_id: str, db: DB, current: Current, request: Request,
):
    await service(request).delete(db, current.principal, knowledge_id)
    return ok(True)


# -- documents -----------------------------------------------------------------------


@aigc_router.get('/docs')
async def list_docs(
    db: DB, current: Current, request: Request,
    knowledge_id: str = Query(alias='knowledgeId'),
):
    svc = service(request)
    rows = await svc.list_docs(db, current.principal, knowledge_id)
    return ok([svc.doc_dto(row) for row in rows])


@aigc_router.post('/docs')
async def create_doc(body: DocumentInput, db: DB, current: Current, request: Request):
    if not body.knowledge_id:
        raise PlatformError('COMMON_400', 'knowledgeId 不能为空')
    svc = service(request)
    row = await svc.create_document(db, current.principal, body.knowledge_id, body)
    return ok(svc.doc_dto(row))


@aigc_router.post('/docs/upload')
async def upload_doc(
    request: Request, db: DB, current: Current,
    file: UploadFile = File(...),
    knowledge_id: str = Form(alias='knowledgeId'),
    name: str | None = Form(default=None),
    enabled: str | None = Form(default=None),
    ingestion_config: str | None = Form(default=None, alias='ingestionConfig'),
    type: str | None = Form(default=None),
):
    svc = service(request)
    await svc.load_owned(db, current.principal, knowledge_id)
    files = request.app.state.file_service
    ref = await files.put(
        db, current.principal, read_upload(file),
        UploadMetadata(purpose='KNOWLEDGE', original_filename=file.filename,
                       media_type=file.content_type),
    )
    ext = file_ext(file.filename or '') or None
    body = DocumentInput(
        knowledge_id=knowledge_id,
        name=name or (file.filename or 'document'),
        type=type or 'FILE',
        enabled=_enabled(enabled),
        ingestion_config=ingestion_config,
    )
    row = await svc.create_document(
        db, current.principal, knowledge_id, body,
        oss_id=ref.id, size=ref.size, ext=ext,
    )
    return ok(svc.doc_dto(row))


@aigc_router.get('/docs/{doc_id}')
async def get_doc(
    doc_id: str, db: DB, current: Current, request: Request,
    knowledge_id: str | None = Query(default=None, alias='knowledgeId'),
):
    svc = service(request)
    row = await svc.get_doc(db, current.principal, knowledge_id, doc_id)
    return ok(svc.doc_dto(row))


@aigc_router.put('/docs/{doc_id}')
async def update_doc(
    doc_id: str, body: DocumentInput, db: DB, current: Current, request: Request,
):
    svc = service(request)
    row = await svc.update_document(
        db, current.principal, body.knowledge_id, doc_id, body,
    )
    return ok(svc.doc_dto(row))


@aigc_router.delete('/docs/{doc_id}')
async def delete_doc(
    doc_id: str, db: DB, current: Current, request: Request,
    knowledge_id: str | None = Query(default=None, alias='knowledgeId'),
):
    await service(request).delete_document(
        db, current.principal, knowledge_id, doc_id,
    )
    return ok(True)


# -- indexing and segments -----------------------------------------------------------


@core_router.post('/knowledges/{knowledge_id}/index')
async def index_knowledge(
    knowledge_id: str, body: IndexInput, db: DB, current: Current, request: Request,
):
    result = await service(request).index(db, current.principal, knowledge_id, body)
    job_ids = result.pop('jobIds', [])
    if job_ids:
        # Delivery happens only after the transaction commits; the job row is the fact.
        await db.commit()
        await request.app.state.job_dispatcher.schedule(job_ids)
    return ok(result)


@core_router.post('/knowledges/{knowledge_id}/parse-preview')
async def parse_preview(
    knowledge_id: str, body: PreviewInput, db: DB, current: Current, request: Request,
):
    return ok(await service(request).preview(db, current.principal, knowledge_id, body))


@core_router.get('/knowledges/{knowledge_id}/index-status')
async def index_status(
    knowledge_id: str, db: DB, current: Current, request: Request,
    docs_ids: list[str] | None = Query(default=None, alias='docsIds'),
):
    return ok(await service(request).index_status(
        db, current.principal, knowledge_id, docs_ids or [],
    ))


@core_router.get('/knowledges/{knowledge_id}/segments')
async def list_segments(
    knowledge_id: str, db: DB, current: Current, request: Request,
    docs_id: str | None = Query(default=None, alias='docsId'),
):
    svc = service(request)
    rows = await svc.segments(db, current.principal, knowledge_id, docs_id)
    return ok([svc.segment_dto(row) for row in rows])


@core_router.put('/knowledges/{knowledge_id}/segments/{segment_id}')
async def update_segment(
    knowledge_id: str, segment_id: str, body: SegmentInput,
    db: DB, current: Current, request: Request,
):
    await service(request).update_segment(
        db, current.principal, knowledge_id, segment_id, body,
    )
    return ok(True)


@core_router.put('/knowledges/{knowledge_id}/segments/{segment_id}/enabled')
async def set_segment_enabled(
    knowledge_id: str, segment_id: str, body: SegmentEnabledInput,
    db: DB, current: Current, request: Request,
):
    await service(request).set_segment_enabled(
        db, current.principal, knowledge_id, segment_id, body.enabled,
    )
    return ok(True)


@core_router.post('/knowledges/{knowledge_id}/segments/{segment_id}/reindex')
async def reindex_segment(
    knowledge_id: str, segment_id: str, db: DB, current: Current, request: Request,
):
    await service(request).reindex_segment(
        db, current.principal, knowledge_id, segment_id,
    )
    return ok(True)


@core_router.delete('/knowledges/{knowledge_id}/segments/{segment_id}')
async def delete_segment(
    knowledge_id: str, segment_id: str, db: DB, current: Current, request: Request,
):
    await service(request).delete_segment(
        db, current.principal, knowledge_id, segment_id,
    )
    return ok(True)


@core_router.delete('/knowledges/{knowledge_id}/segments')
async def delete_segments(
    knowledge_id: str, body: SegmentBatchInput,
    db: DB, current: Current, request: Request,
):
    await service(request).delete_segments(
        db, current.principal, knowledge_id, body.segment_ids,
    )
    return ok(True)


# -- retrieval configuration, reparse and job status ---------------------------------


@aigc_router.get('/knowledge/{knowledge_id}/retrieval-config')
@aigc_router.get('/knowledges/{knowledge_id}/retrieval-config')
async def get_retrieval_config(
    knowledge_id: str, db: DB, current: Current, request: Request,
):
    svc = service(request)
    return ok(await svc.retrieval_config(db, current.principal, knowledge_id))


@aigc_router.put('/knowledge/{knowledge_id}/retrieval-config')
@aigc_router.put('/knowledges/{knowledge_id}/retrieval-config')
async def update_retrieval_config(
    knowledge_id: str, body: RetrievalConfigInput,
    db: DB, current: Current, request: Request,
):
    svc = service(request)
    return ok(await svc.update_retrieval_config(
        db, current.principal, knowledge_id, body,
    ))


@aigc_router.post('/docs/{doc_id}/reparse')
async def reparse_doc(
    doc_id: str, body: ReparseInput, db: DB, current: Current, request: Request,
    knowledge_id: str | None = Query(default=None, alias='knowledgeId'),
):
    result = await service(request).request_reparse(
        db, current.principal, knowledge_id, doc_id, body,
    )
    # Delivery happens only after the transaction commits; the job row is the fact.
    await db.commit()
    await request.app.state.job_dispatcher.schedule([result['jobId']])
    return ok(result)


@aigc_router.get('/jobs/{job_id}')
async def get_job(
    job_id: str, db: DB, principal: JobCurrent, request: Request,
):
    return ok(await service(request).get_job(db, principal, job_id))
