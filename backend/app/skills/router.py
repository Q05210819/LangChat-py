"""Skill HTTP contract: upload, browse, edit, download and enable/disable.

Uploads are streamed with an explicit byte budget so an oversized archive is rejected
before it is buffered whole. Folder uploads receive the browser's relative paths as a
parallel form field; the installer validates every path again.
"""

from urllib.parse import quote

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import Response

from app.api.errors import PlatformError, ok
from app.auth.router import DB, Current
from app.files.router import CHUNK_SIZE
from app.skills.schemas import SkillFileInput, SkillInput, SkillVersionInput
from app.skills.service import SkillService, tags_list, tags_text

router = APIRouter(prefix='/api/v1/aigc/skills', tags=['skills'])


def _service(request: Request) -> SkillService:
    return request.app.state.skill_service


async def _read_limited(upload: UploadFile, limit: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while chunk := await upload.read(CHUNK_SIZE):
        total += len(chunk)
        if total > limit:
            raise PlatformError('SKILL_PACKAGE_TOO_LARGE', '技能文件超过大小限制', 400)
        chunks.append(chunk)
    return b''.join(chunks)


async def _folder_items(
    files: list[UploadFile], paths: list[str] | None, limit: int,
) -> list[tuple[str, bytes]]:
    if paths and len(paths) != len(files):
        raise PlatformError('COMMON_400', 'paths 数量必须与文件数量一致', 400)
    items: list[tuple[str, bytes]] = []
    remaining = limit
    for index, upload in enumerate(files):
        path = paths[index] if paths else (upload.filename or '')
        data = await _read_limited(upload, max(remaining, 0))
        remaining -= len(data)
        items.append((path, data))
    return items


@router.get('')
async def list_skills(request: Request, db: DB, current: Current):
    service = _service(request)
    rows = await service.list(db, current.principal)
    return ok([service.dto(row) for row in rows])


@router.post('/upload/package')
async def upload_package(
    request: Request,
    db: DB,
    current: Current,
    file: UploadFile = File(...),
    tags: str | None = Form(None),
):
    service = _service(request)
    data = await _read_limited(file, service.settings.skill_archive_max_bytes)
    fallback = tags_list(tags_text(tags)) if tags else None
    row = await service.install_package(
        db, current.principal, data, file.filename, fallback,
    )
    return ok(service.dto(row))


@router.post('/upload/folder')
async def upload_folder(
    request: Request,
    db: DB,
    current: Current,
    files: list[UploadFile] = File(...),
    paths: list[str] | None = Form(None),
    tags: str | None = Form(None),
):
    service = _service(request)
    items = await _folder_items(files, paths, service.settings.skill_unpacked_max_bytes)
    fallback = tags_list(tags_text(tags)) if tags else None
    name = paths[0].split('/')[0] if paths else (files[0].filename or None)
    row = await service.install_folder(db, current.principal, items, name, fallback)
    return ok(service.dto(row))


@router.get('/{skill_id}')
async def get_skill(skill_id: str, request: Request, db: DB, current: Current):
    service = _service(request)
    row = await service.load_visible(db, current.principal, skill_id)
    return ok(service.dto(row))


@router.put('/{skill_id}')
async def update_skill(
    skill_id: str, body: SkillInput, request: Request, db: DB, current: Current,
):
    service = _service(request)
    row = await service.update(
        db, current.principal, skill_id, body.model_dump(exclude_unset=True),
    )
    return ok(service.dto(row))


@router.delete('/{skill_id}')
async def delete_skill(skill_id: str, request: Request, db: DB, current: Current):
    service = _service(request)
    await service.delete(db, current.principal, skill_id)
    return ok(True)


@router.get('/{skill_id}/files')
async def list_files(skill_id: str, request: Request, db: DB, current: Current):
    service = _service(request)
    return ok(await service.files(db, current.principal, skill_id))


@router.get('/{skill_id}/file')
async def read_file(
    skill_id: str,
    request: Request,
    db: DB,
    current: Current,
    path: str | None = Query(None),
):
    service = _service(request)
    return ok(await service.read_file(db, current.principal, skill_id, path))


@router.put('/{skill_id}/file')
async def write_file(
    skill_id: str, body: SkillFileInput, request: Request, db: DB, current: Current,
):
    service = _service(request)
    row = await service.write_file(
        db, current.principal, skill_id, body.path, body.content,
    )
    return ok(service.dto(row))


@router.post('/{skill_id}/versions')
async def append_skill_version(
    skill_id: str, body: SkillVersionInput, request: Request, db: DB, current: Current,
):
    service = _service(request)
    actions = [action.model_dump(by_alias=False) for action in body.actions]
    version = await service.append_version(
        db, current.principal, skill_id, actions,
    )
    return ok(service.version_dto(version))


@router.get('/{skill_id}/versions/{version_no}/actions')
async def skill_actions(
    skill_id: str, version_no: int, request: Request, db: DB, current: Current,
):
    service = _service(request)
    return ok(await service.actions_of(db, current.principal, skill_id, version_no))


@router.get('/{skill_id}/download')
async def download_skill(skill_id: str, request: Request, db: DB, current: Current):
    service = _service(request)
    row, data = await service.download(db, current.principal, skill_id)
    filename = quote(f'{row.name}.zip')
    return Response(
        data,
        media_type='application/zip',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{filename}",
            'Cache-Control': 'private, no-store',
        },
    )
