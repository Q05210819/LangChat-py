"""Conversation workspaces, their logical file tree, and artifact events.

Authorization is inherited from the workspace: ``aigc_workspace`` is registered as a resource
and every file operation first authorizes the workspace, then filters child rows by
``workspace_id``. A workspace file only ever surfaces its *logical* path and a signed download
URL; the OSS object key / server path is never exposed. Uploaded artifact bytes are written to
``aigc_oss`` first and the object is bound to the workspace via ``resource_kind/resource_id``.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.data_scope import visible_predicate
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import ResourceRef, authorize, register_resource
from app.auth.principal import Principal
from app.files.entities import StoredFile
from app.files.service import FileService, UploadMetadata
from app.governance.content import ContentSafetyService
from app.runtime.entities import Conversation, Run, RunEventRow
from app.settings import Settings
from app.workspace.entities import FILE_KINDS, Workspace, WorkspaceFile
from app.workspace.schemas import (
    WorkspaceDTO,
    WorkspaceFileDTO,
    WorkspaceFileRefInput,
)

register_resource('workspace', Workspace)

# Bytes captured from a text-ish upload that are fed to the content-safety check.
_SCAN_BYTES = 8192


def _iter_bytes(data: bytes) -> AsyncIterator[bytes]:
    async def generator():
        for start in range(0, len(data), 64 * 1024):
            yield data[start:start + 64 * 1024]
    return generator()


def sanitize_path(raw: str | None, default_name: str) -> str:
    """Normalise a workspace logical path and reject traversal / absolute paths."""
    value = (raw or '').replace('\\', '/').strip()
    if not value:
        value = default_name
    value = value.lstrip('/')
    parts: list[str] = []
    for segment in value.split('/'):
        if segment in ('', '.'):
            continue
        if segment == '..' or '\x00' in segment or ':' in segment:
            raise PlatformError('WORKSPACE_PATH_INVALID', '非法的文件路径', 400)
        parts.append(segment)
    if not parts:
        raise PlatformError('WORKSPACE_PATH_INVALID', '非法的文件路径', 400)
    return '/'.join(parts)


def _normalize_kind(value: str | None) -> str:
    kind = (value or 'INPUT').strip().upper()
    if kind not in FILE_KINDS:
        raise PlatformError('WORKSPACE_FILE_KIND_INVALID', f'未知文件类型 {value}', 400)
    return kind


class WorkspaceService:
    def __init__(
        self, settings: Settings, files: FileService,
        content: ContentSafetyService | None = None,
    ):
        self.settings = settings
        self.file_service = files
        self.content = content or ContentSafetyService(settings)

    # ---- DTOs ---------------------------------------------------------------
    def dto(self, row: Workspace) -> WorkspaceDTO:
        return WorkspaceDTO(
            id=row.id,
            conversation_id=row.conversation_id,
            name=row.name,
            status=row.status,
            owner_id=row.owner_id,
            department_id=row.department_id,
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    def file_dto(self, row: WorkspaceFile, organization_id: str) -> WorkspaceFileDTO:
        return WorkspaceFileDTO(
            id=row.id,
            workspace_id=row.workspace_id,
            name=row.name,
            path=row.path,
            media_type=row.media_type,
            size=row.size,
            kind=row.kind,
            run_id=row.run_id,
            created_by=row.created_by,
            create_time=row.create_time,
            # Signed, short-lived, workspace-authorized download URL only.
            url=self.file_service.signed_url(row.oss_id, organization_id),
        )

    # ---- Workspace CRUD -----------------------------------------------------
    async def list(self, db: AsyncSession, principal: Principal) -> list[Workspace]:
        predicate = await visible_predicate(
            db, Workspace, principal, 'read', kind='workspace',
        )
        rows = await db.scalars(select(Workspace).where(predicate).order_by(
            Workspace.update_time.desc(), Workspace.id,
        ))
        return list(rows)

    async def load(
        self, db: AsyncSession, principal: Principal, workspace_id: str, *,
        action: str = 'read',
    ) -> Workspace:
        await authorize(db, principal, action, ResourceRef('workspace', workspace_id))
        row = await db.scalar(select(Workspace).where(
            Workspace.id == workspace_id,
            Workspace.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '工作空间不存在', 404)
        return row

    async def _department(self, db: AsyncSession, user_id: str | None) -> str | None:
        if not user_id:
            return None
        return await db.scalar(select(UserDepartment.department_id).where(
            UserDepartment.user_id == user_id,
            UserDepartment.is_primary.is_(True),
        ))

    async def create(
        self, db: AsyncSession, principal: Principal,
        conversation_id: str | None, name: str | None,
    ) -> Workspace:
        if principal.kind != 'USER' or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限创建工作空间', 403)
        if conversation_id:
            conversation = await db.scalar(select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.organization_id == principal.organization_id,
            ))
            if conversation is None:
                raise PlatformError('COMMON_404', '会话不存在', 404)
        row = Workspace(
            organization_id=principal.organization_id,
            owner_id=principal.user_id,
            department_id=await self._department(db, principal.user_id),
            conversation_id=conversation_id,
            name=(name or '').strip() or '默认工作空间',
            status='ACTIVE',
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        try:
            await db.flush()
        except IntegrityError as exc:
            raise PlatformError(
                'WORKSPACE_EXISTS', '该会话下已存在同名工作空间', 400,
            ) from exc
        return row

    # ---- File tree ----------------------------------------------------------
    async def files(
        self, db: AsyncSession, principal: Principal, workspace_id: str,
        path_prefix: str | None = None,
    ) -> list[WorkspaceFile]:
        workspace = await self.load(db, principal, workspace_id, action='read')
        conditions = [WorkspaceFile.workspace_id == workspace.id]
        if path_prefix:
            prefix = path_prefix.replace('\\', '/').strip().lstrip('/')
            if '..' in prefix.split('/'):
                raise PlatformError('WORKSPACE_PATH_INVALID', '非法的文件路径', 400)
            conditions.append(WorkspaceFile.path.like(f'{prefix}%'))
        rows = await db.scalars(select(WorkspaceFile).where(*conditions).order_by(
            WorkspaceFile.path, WorkspaceFile.create_time,
        ))
        return list(rows)

    async def _scan(
        self, db: AsyncSession, principal: Principal, text: str, *, media_type: str | None,
    ) -> None:
        scope = 'INPUT' if (media_type or '').startswith('text/') else 'MEDIA'
        decision = await self.content.check(
            db, text=text, direction=scope, principal=principal,
        )
        if not decision.allows_side_effect():
            raise PlatformError(
                'WORKSPACE_CONTENT_BLOCKED', '文件内容未通过内容安全策略', 400,
            )

    async def _register(
        self, db: AsyncSession, principal: Principal, workspace: Workspace, *,
        oss_id: str, path: str, name: str, media_type: str, size: int, kind: str,
        run_id: str | None,
    ) -> WorkspaceFile:
        if kind == 'ARTIFACT' and not run_id:
            raise PlatformError(
                'WORKSPACE_ARTIFACT_RUN_REQUIRED', '产物文件必须关联运行', 400,
            )
        row = WorkspaceFile(
            organization_id=workspace.organization_id,
            workspace_id=workspace.id, oss_id=oss_id, path=path, name=name,
            media_type=media_type, size=size, kind=kind, run_id=run_id,
            created_by=principal.user_id, create_time=now_ms(),
        )
        db.add(row)
        try:
            await db.flush()
        except IntegrityError as exc:
            raise PlatformError(
                'WORKSPACE_FILE_EXISTS', '该路径下已存在文件', 400,
            ) from exc
        if kind == 'ARTIFACT':
            await self._emit_artifact(db, principal, workspace, row)
        return row

    async def upload(
        self, db: AsyncSession, principal: Principal, workspace_id: str, *,
        data: bytes, filename: str, media_type: str | None, path: str | None,
        kind: str | None, run_id: str | None,
    ) -> WorkspaceFile:
        workspace = await self.load(db, principal, workspace_id, action='update')
        kind = _normalize_kind(kind)
        logical = sanitize_path(path, filename)
        scan_text = f'{filename}\n{data[:_SCAN_BYTES].decode("utf-8", "ignore")}'
        await self._scan(db, principal, scan_text, media_type=media_type)
        ref = await self.file_service.put(
            db, principal, _iter_bytes(data),
            UploadMetadata(
                purpose=f'workspace:{workspace_id}',
                original_filename=filename, media_type=media_type,
            ),
        )
        stored = await db.get(StoredFile, ref.id)
        stored.resource_kind = 'workspace'
        stored.resource_id = workspace_id
        return await self._register(
            db, principal, workspace, oss_id=ref.id, path=logical,
            name=stored.original_filename or filename, media_type=ref.media_type,
            size=ref.size, kind=kind, run_id=run_id,
        )

    async def add_existing(
        self, db: AsyncSession, principal: Principal, workspace_id: str,
        body: WorkspaceFileRefInput,
    ) -> WorkspaceFile:
        workspace = await self.load(db, principal, workspace_id, action='update')
        kind = _normalize_kind(body.kind)
        stored = await self.file_service.load(db, principal, body.file_id)
        name = (body.name or stored.original_filename or stored.object_key).strip()
        logical = sanitize_path(body.path, name)
        await self._scan(
            db, principal, f'{name}\n{stored.original_filename or ""}',
            media_type=stored.media_type,
        )
        return await self._register(
            db, principal, workspace, oss_id=stored.id, path=logical, name=name,
            media_type=stored.media_type, size=stored.size, kind=kind,
            run_id=body.run_id,
        )

    async def delete_file(
        self, db: AsyncSession, principal: Principal, workspace_id: str, file_id: str,
    ) -> bool:
        workspace = await self.load(db, principal, workspace_id, action='update')
        row = await db.scalar(select(WorkspaceFile).where(
            WorkspaceFile.id == file_id,
            WorkspaceFile.workspace_id == workspace.id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '文件不存在', 404)
        stored = await db.get(StoredFile, row.oss_id)
        await db.delete(row)
        if (
            stored is not None and stored.resource_kind == 'workspace'
            and stored.resource_id == workspace.id
        ):
            stored.revoked_at = now_ms()
            self.file_service.storage.delete(stored.object_key)
        await db.flush()
        return True

    async def _emit_artifact(
        self, db: AsyncSession, principal: Principal, workspace: Workspace,
        row: WorkspaceFile,
    ) -> None:
        run = await db.get(Run, row.run_id)
        if run is None or run.organization_id != workspace.organization_id:
            raise PlatformError('WORKSPACE_RUN_NOT_FOUND', '关联运行不存在', 400)
        # Only the resource id, file name and mime type go into the event: never private
        # content or the OSS object key.
        payload = {'fileId': row.oss_id, 'filename': row.name, 'mimeType': row.media_type}
        last_seq = await db.scalar(select(func.max(RunEventRow.seq)).where(
            RunEventRow.run_id == run.id,
        ))
        db.add(RunEventRow(
            run_id=run.id,
            organization_id=run.organization_id,
            principal_id=run.principal_id,
            agent_id=run.agent_id,
            conversation_id=run.conversation_id,
            chat_id=run.id,
            message_id=run.id,
            seq=(last_seq or 0) + 1,
            type='artifact.created',
            schema_version=1,
            payload=json.dumps(payload, ensure_ascii=False),
            create_time=now_ms(),
        ))
        await db.flush()
