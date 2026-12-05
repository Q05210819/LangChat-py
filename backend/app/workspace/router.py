"""Workspace and workspace-file HTTP contract (WS7)."""

from fastapi import APIRouter, Query, Request
from starlette.datastructures import UploadFile

from app.api.errors import PlatformError, ok
from app.auth.router import DB, Current
from app.workspace.schemas import WorkspaceFileRefInput, WorkspaceInput

router = APIRouter(prefix='/api/v1/aigc', tags=['workspace'])

_READ_CHUNK = 64 * 1024


def service(request: Request):
    return request.app.state.workspace_service


async def _collect(upload: UploadFile, max_bytes: int) -> bytes:
    data = bytearray()
    while chunk := await upload.read(_READ_CHUNK):
        data.extend(chunk)
        if len(data) > max_bytes:
            raise PlatformError(
                'FILE_413', f'文件不能超过 {max_bytes // (1024 * 1024)} MB', 413,
            )
    if not data:
        raise PlatformError('FILE_400', '不能上传空文件', 400)
    return bytes(data)


@router.get('/workspaces')
async def list_workspaces(db: DB, current: Current, request: Request):
    svc = service(request)
    return ok([svc.dto(row) for row in await svc.list(db, current.principal)])


@router.post('/workspaces')
async def create_workspace(
    body: WorkspaceInput, db: DB, current: Current, request: Request,
):
    svc = service(request)
    row = await svc.create(db, current.principal, body.conversation_id, body.name)
    return ok(svc.dto(row))


@router.get('/workspaces/{workspace_id}/files')
async def list_files(
    workspace_id: str, db: DB, current: Current, request: Request,
    path_prefix: str | None = Query(default=None, alias='pathPrefix'),
):
    svc = service(request)
    rows = await svc.files(db, current.principal, workspace_id, path_prefix)
    return ok([svc.file_dto(row, current.principal.organization_id) for row in rows])


@router.post('/workspaces/{workspace_id}/files')
async def add_file(workspace_id: str, request: Request, db: DB, current: Current):
    svc = service(request)
    content_type = request.headers.get('content-type', '')
    if content_type.startswith('multipart/'):
        form = await request.form()
        upload = form.get('file')
        if not isinstance(upload, UploadFile):
            raise PlatformError('FILE_400', '缺少上传文件', 400)
        data = await _collect(upload, request.app.state.settings.max_file_bytes)
        row = await svc.upload(
            db, current.principal, workspace_id,
            data=data,
            filename=upload.filename or 'file',
            media_type=upload.content_type,
            path=_form_value(form, 'path'),
            kind=_form_value(form, 'kind'),
            run_id=_form_value(form, 'runId'),
        )
    else:
        body = WorkspaceFileRefInput.model_validate(await request.json())
        row = await svc.add_existing(db, current.principal, workspace_id, body)
    return ok(svc.file_dto(row, current.principal.organization_id))


@router.delete('/workspaces/{workspace_id}/files/{file_id}')
async def delete_file(
    workspace_id: str, file_id: str, request: Request, db: DB, current: Current,
):
    svc = service(request)
    return ok(await svc.delete_file(db, current.principal, workspace_id, file_id))


def _form_value(form, key: str) -> str | None:
    value = form.get(key)
    return value if isinstance(value, str) and value else None
