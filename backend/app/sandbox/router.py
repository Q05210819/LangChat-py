"""Sandbox execution HTTP contract (WS7)."""

from fastapi import APIRouter, Request

from app.api.errors import ok
from app.auth.router import DB, Current
from app.sandbox.schemas import SandboxExecuteInput

router = APIRouter(prefix='/api/v1/aigc', tags=['sandbox'])


def service(request: Request):
    return request.app.state.sandbox_service


@router.post('/sandbox/execute')
async def execute(
    body: SandboxExecuteInput, request: Request, db: DB, current: Current,
):
    svc = service(request)
    execution = await svc.execute(db, current.principal, body)
    # Commit the execution + job rows before the inline worker claims the job.
    await db.commit()
    await request.app.state.job_dispatcher.schedule([execution.job_id])
    return ok({
        'executionId': execution.id,
        'jobId': execution.job_id,
        'status': execution.status,
    })


@router.get('/sandbox/executions/{execution_id}')
async def execution_detail(execution_id: str, request: Request, db: DB, current: Current):
    svc = service(request)
    row = await svc.load(db, current.principal, execution_id)
    return ok(await svc.dto(db, row))
