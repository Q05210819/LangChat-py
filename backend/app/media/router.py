"""Media generation HTTP contract (WS4).

Image generation and OCR are synchronous; video generation returns a durable task that is
polled through ``GET /api/v1/media/tasks/{taskId}``. With media disabled the endpoints fail
closed with an explicit ``MEDIA_PROVIDER_UNAVAILABLE`` (503) rather than fabricating output.
"""

from fastapi import APIRouter, Depends, Request

from app.api.errors import ok
from app.auth.router import DB, Current
from app.features.gate import require_feature
from app.media.schemas import (
    ImageGenerateInput,
    ImageRecognitionInput,
    VideoGenerateInput,
)

router = APIRouter(prefix='/api/v1', tags=['media'])


def service(request: Request):
    return request.app.state.media_service


@router.post('/image/generate')
async def image_generate(
    body: ImageGenerateInput, request: Request, db: DB, current: Current,
    _feature: None = Depends(require_feature('media')),
):
    svc = service(request)
    dto = await svc.image_generate(db, current.principal, body)
    await db.commit()
    return ok(dto)


@router.post('/image/recognition')
async def image_recognition(
    body: ImageRecognitionInput, request: Request, db: DB, current: Current,
    _feature: None = Depends(require_feature('media')),
):
    svc = service(request)
    dto = await svc.recognize_image(db, current.principal, body)
    await db.commit()
    return ok(dto)


@router.post('/video/generate')
async def video_generate(
    body: VideoGenerateInput, request: Request, db: DB, current: Current,
    _feature: None = Depends(require_feature('media')),
):
    svc = service(request)
    task = await svc.submit_video(db, current.principal, body)
    # Commit the media task + job rows before the inline worker claims the job.
    await db.commit()
    await request.app.state.job_dispatcher.schedule([task.job_id])
    return ok({
        'taskId': task.id, 'jobId': task.job_id, 'status': task.status,
    })


@router.get('/media/tasks/{task_id}')
async def media_task(
    task_id: str, request: Request, db: DB, current: Current,
    _feature: None = Depends(require_feature('media')),
):
    svc = service(request)
    row = await svc.get_task(db, current.principal, task_id)
    return ok(await svc.task_dto(row))
