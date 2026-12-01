from collections.abc import AsyncIterator

from fastapi import APIRouter, File, Request, UploadFile
from starlette.responses import StreamingResponse

from app.api.errors import PlatformError, ok
from app.auth import service as auth_service
from app.auth.router import DB, Current
from app.files.entities import StoredFile
from app.files.service import UploadMetadata

router = APIRouter(prefix='/api/v1/aigc/oss', tags=['files'])

CHUNK_SIZE = 64 * 1024


async def read_upload(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(CHUNK_SIZE):
        yield chunk


def stream(row: StoredFile, request: Request, *, signed: bool) -> StreamingResponse:
    files = request.app.state.file_service
    return StreamingResponse(
        files.chunks(row),
        media_type=row.media_type,
        headers={
            'Content-Disposition': files.disposition(row),
            'Cache-Control': 'private, max-age=0' if not signed else 'private, no-store',
            'X-Content-Type-Options': 'nosniff',
        },
    )


@router.post('/upload')
async def upload(request: Request, db: DB, current: Current, file: UploadFile = File(...)):
    files = request.app.state.file_service
    ref = await files.put(
        db, current.principal, read_upload(file),
        UploadMetadata(purpose='ATTACHMENT', original_filename=file.filename,
                       media_type=file.content_type),
    )
    row = await db.get(StoredFile, ref.id)
    return ok(files.dto(row))


@router.get('')
async def list_files(request: Request, db: DB, current: Current):
    files = request.app.state.file_service
    return ok([files.dto(row) for row in await files.list_owned(db, current.principal)])


@router.get('/{file_id}')
async def detail(file_id: str, request: Request, db: DB, current: Current):
    files = request.app.state.file_service
    return ok(files.dto(await files.load(db, current.principal, file_id)))


@router.delete('/{file_id}')
async def remove(file_id: str, request: Request, db: DB, current: Current):
    files = request.app.state.file_service
    return ok(await files.revoke(db, current.principal, file_id))


@router.get('/{file_id}/content')
async def content(
    file_id: str, request: Request, db: DB,
    expires: int | None = None, signature: str | None = None,
):
    files = request.app.state.file_service
    if signature is not None or expires is not None:
        if not files.verify_signature(file_id, expires, signature):
            raise PlatformError('FILE_403', '下载链接无效或已过期', 403)
        row = await files.load_signed(db, file_id)
        return stream(row, request, signed=True)

    identity = await auth_service.authenticate(
        db, request.headers.get('Authorization'), request.app.state.settings,
    )
    row = await files.load(db, identity.principal, file_id)
    return stream(row, request, signed=False)
