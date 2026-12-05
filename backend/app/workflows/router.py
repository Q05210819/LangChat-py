"""Workflow, template and durable run endpoints.

Reads use a short-lived session per request. Run creation commits before the job is
scheduled, and the SSE variant streams committed events from the database (never from an
in-process buffer), so a client can reconnect with ``afterSeq`` after a dropped
connection and continue exactly where it stopped.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse

from app.api.errors import PlatformError, ok
from app.api.sse import platform_sse
from app.auth import service as auth_service
from app.auth.service import Identity
from app.features.gate import ensure_feature
from app.tenancy.context import set_context
from app.workflows.entities import WorkflowTemplateRevision
from app.workflows.execution import WorkflowRunService
from app.workflows.schemas import (
    WorkflowFromTemplateInput,
    WorkflowInput,
    WorkflowPublishInput,
    WorkflowRunResumeInput,
    WorkflowTemplateInput,
    WorkflowTestRunInput,
    WorkflowValidateInput,
)
from app.workflows.service import WorkflowService

router = APIRouter(prefix='/api/v1/aigc', tags=['workflows'])


async def identity(request: Request) -> Identity:
    async with request.app.state.database.sessions() as db:
        identity = await auth_service.authenticate(
            db, request.headers.get('Authorization'), request.app.state.settings,
        )
    set_context(identity.principal.organization_id, identity.principal.account_id or '')
    return identity


Current = Annotated[Identity, Depends(identity)]


def workflows(request: Request) -> WorkflowService:
    return WorkflowService(request.app.state.settings)


def runs(request: Request) -> WorkflowRunService:
    return request.app.state.workflow_runs


def _stream(run_id: str, request: Request, after_seq: int = 0) -> StreamingResponse:
    return StreamingResponse(
        platform_sse(runs(request).stream_events(run_id, after_seq)),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


# -- workflows -----------------------------------------------------------------------


@router.get('/workflows')
async def list_workflows(request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        rows = await svc.list(db, current.principal)
        return ok([await svc.dto(db, row) for row in rows])


@router.post('/workflows')
async def create_workflow(body: WorkflowInput, request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        await ensure_feature(db, current.principal.organization_id, 'workflows')
        row = await svc.create(db, current.principal, body)
        return ok(await svc.dto(db, row))


@router.post('/workflows/from-template')
async def workflow_from_template(
    body: WorkflowFromTemplateInput, request: Request, current: Current,
):
    svc = workflows(request)
    if not body.template_revision_id:
        raise PlatformError(
            'COMMON_400', 'templateRevisionId 不能为空', 400,
        )
    async with request.app.state.database.sessions.begin() as db:
        source = await db.get(WorkflowTemplateRevision, body.template_revision_id)
        if source is None:
            raise PlatformError('COMMON_404', '工作流模板版本不存在', 404)
        row = await svc.instantiate_from_template(
            db, current.principal, source.template_id, body,
        )
        revision = await svc.current_revision(db, row)
        return ok({
            'workflow': (await svc.dto(db, row)).model_dump(by_alias=True),
            'revision': svc.revision_dto(revision).model_dump(by_alias=True),
        })


@router.get('/workflows/{workflow_id}')
async def get_workflow(workflow_id: str, request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        row = await svc.load_visible(db, current.principal, workflow_id)
        return ok(await svc.dto(db, row))


@router.put('/workflows/{workflow_id}')
async def update_workflow(
    workflow_id: str, body: WorkflowInput, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        row = await svc.update(db, current.principal, workflow_id, body)
        return ok(await svc.dto(db, row))


@router.delete('/workflows/{workflow_id}')
async def delete_workflow(workflow_id: str, request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        await svc.delete(db, current.principal, workflow_id)
        return ok(True)


@router.get('/workflows/{workflow_id}/revisions')
async def list_workflow_revisions(workflow_id: str, request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        return ok(await svc.revisions(db, current.principal, workflow_id))


@router.get('/workflows/{workflow_id}/revisions/{revision_id}')
async def get_workflow_revision(
    workflow_id: str, revision_id: str, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        return ok(await svc.get_revision(
            db, current.principal, workflow_id, revision_id,
        ))


@router.post('/workflows/{workflow_id}/validate')
async def validate_workflow(
    workflow_id: str, body: WorkflowValidateInput, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        return ok(await svc.validate(db, current.principal, workflow_id, body))


@router.post('/workflows/{workflow_id}/publish')
async def publish_workflow(
    workflow_id: str, body: WorkflowPublishInput, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        row = await svc.publish(
            db, current.principal, workflow_id, body.revision_id,
        )
        return ok({'status': row.status, 'revisionId': row.current_revision_id})


# -- templates -----------------------------------------------------------------------


@router.get('/workflow-templates')
async def list_workflow_templates(request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        rows = await svc.list_templates(db, current.principal)
        return ok([await svc.template_dto(db, row) for row in rows])


@router.post('/workflow-templates')
async def create_workflow_template(
    body: WorkflowTemplateInput, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        row = await svc.create_template(db, current.principal, body)
        return ok(await svc.template_dto(db, row))


@router.get('/workflow-templates/{template_id}')
async def get_workflow_template(template_id: str, request: Request, current: Current):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        row = await svc.load_template_visible(db, current.principal, template_id)
        return ok(await svc.template_dto(db, row))


@router.put('/workflow-templates/{template_id}')
async def update_workflow_template(
    template_id: str, body: WorkflowTemplateInput, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        row = await svc.update_template(db, current.principal, template_id, body)
        return ok(await svc.template_dto(db, row))


@router.delete('/workflow-templates/{template_id}')
async def delete_workflow_template(
    template_id: str, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions.begin() as db:
        await svc.delete_template(db, current.principal, template_id)
        return ok(True)


@router.get('/workflow-templates/{template_id}/revisions')
async def list_workflow_template_revisions(
    template_id: str, request: Request, current: Current,
):
    svc = workflows(request)
    async with request.app.state.database.sessions() as db:
        return ok(await svc.template_revisions(
            db, current.principal, template_id,
        ))


# -- runs ----------------------------------------------------------------------------


@router.post('/workflows/{workflow_id}/test-runs')
async def create_test_run(
    workflow_id: str, body: WorkflowTestRunInput, request: Request, current: Current,
):
    service = runs(request)
    async with request.app.state.database.sessions.begin() as db:
        run, job_id = await service.create_test_run(
            db, current.principal, workflow_id, body,
        )
        dto = await service.run_dto(db, current.principal, run.id)
        run_id = run.id
    await request.app.state.job_dispatcher.schedule([job_id])
    if body.stream:
        return _stream(run_id, request)
    return ok(dto)


@router.get('/runs/{run_id}')
async def get_run(run_id: str, request: Request, current: Current):
    service = runs(request)
    async with request.app.state.database.sessions() as db:
        return ok(await service.run_dto(db, current.principal, run_id))


@router.get('/runs/{run_id}/events')
async def list_run_events(
    run_id: str, request: Request, current: Current,
    after_seq: int = Query(0, alias='afterSeq', ge=0),
    limit: int = Query(100, ge=1, le=500),
):
    service = runs(request)
    async with request.app.state.database.sessions() as db:
        return ok(await service.events(
            db, current.principal, run_id, after_seq, limit,
        ))


@router.post('/runs/{run_id}/resume')
async def resume_run(
    run_id: str, body: WorkflowRunResumeInput, request: Request, current: Current,
    stream: bool = Query(False),
    after_seq: int = Query(0, alias='afterSeq', ge=0),
):
    service = runs(request)
    async with request.app.state.database.sessions.begin() as db:
        run, job_id = await service.resume(db, current.principal, run_id, body)
        dto = await service.run_dto(db, current.principal, run.id)
    if job_id is not None:
        await request.app.state.job_dispatcher.schedule([job_id])
    if stream:
        return _stream(run_id, request, after_seq)
    return ok(dto)


@router.post('/runs/{run_id}/cancel')
async def cancel_run(run_id: str, request: Request, current: Current):
    service = runs(request)
    async with request.app.state.database.sessions.begin() as db:
        await service.cancel(db, current.principal, run_id)
        return ok(True)
