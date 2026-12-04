"""Memory endpoints (M4 WS6).

Route order matters: ``/memory/settings`` is declared before ``/memory/{memory_id}`` so the
literal path is not captured as an id. Mutations that enqueue a job commit before the
dispatcher is scheduled — the job row is the durable fact.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.api.errors import ok
from app.auth.router import DB, Current
from app.memory.schemas import (
    MemoryClearResult,
    MemoryConfirmInput,
    MemoryDeleteResult,
    MemorySettingInput,
    MemoryUpdateInput,
)
from app.memory.service import MemoryService

router = APIRouter(prefix='/api/v1/aigc', tags=['memory'])


def service(request: Request) -> MemoryService:
    return MemoryService(request.app.state.settings, request.app.state.database)


@router.get('/memory')
async def list_memories(
    db: DB, current: Current, request: Request,
    kind: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    status: str | None = Query(default=None),
):
    return ok(await service(request).list_memories(
        db, current.principal, kind=kind, scope=scope, status=status,
    ))


@router.get('/memory/settings')
async def get_memory_settings(db: DB, current: Current, request: Request):
    return ok(await service(request).get_settings(db, current.principal))


@router.put('/memory/settings')
async def put_memory_settings(
    body: MemorySettingInput, db: DB, current: Current, request: Request,
):
    return ok(await service(request).put_settings(db, current.principal, body))


@router.post('/memory/clear')
async def clear_memories(db: DB, current: Current, request: Request):
    count, job_id = await service(request).clear_memories(db, current.principal)
    await db.commit()
    await request.app.state.job_dispatcher.schedule([job_id])
    return ok(MemoryClearResult(deleted_count=count, cleanup_job_id=job_id))


@router.get('/memory/cleanup-jobs/{job_id}')
async def get_cleanup_job(
    job_id: str, db: DB, current: Current, request: Request,
):
    return ok(await service(request).get_cleanup_job(db, current.principal, job_id))


@router.post('/memory/{memory_id}/confirm')
async def confirm_memory(
    memory_id: str, body: MemoryConfirmInput, db: DB, current: Current, request: Request,
):
    result = await service(request).confirm_memory(
        db, current.principal, memory_id, body,
    )
    await db.commit()
    if result.embed_job_id:
        await request.app.state.job_dispatcher.schedule([result.embed_job_id])
    return ok({'memory': result.memory, 'embedJobId': result.embed_job_id})


@router.get('/memory/{memory_id}')
async def get_memory(memory_id: str, db: DB, current: Current, request: Request):
    return ok(await service(request).get_memory(db, current.principal, memory_id))


@router.put('/memory/{memory_id}')
async def update_memory(
    memory_id: str, body: MemoryUpdateInput, db: DB, current: Current, request: Request,
):
    result = await service(request).update_memory(
        db, current.principal, memory_id, body,
    )
    await db.commit()
    if result.embed_job_id:
        await request.app.state.job_dispatcher.schedule([result.embed_job_id])
    return ok({'memory': result.memory, 'embedJobId': result.embed_job_id})


@router.delete('/memory/{memory_id}')
async def delete_memory(memory_id: str, db: DB, current: Current, request: Request):
    deleted, job_id = await service(request).delete_memory(
        db, current.principal, memory_id,
    )
    await db.commit()
    await request.app.state.job_dispatcher.schedule([job_id])
    return ok(MemoryDeleteResult(deleted=deleted, cleanup_job_id=job_id))