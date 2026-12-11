"""Skill lifecycle: install, immutable edit versions, file browsing and tool documents.

Workspaces live outside the database at ``<skill_root>/<skill_id>/<version_id>/``. A
version directory is assembled in a temporary directory and atomically renamed into
place, so a reader never observes a half-written snapshot. Editing copies the current
snapshot to a new version; the old version stays byte-for-byte readable.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile
from pathlib import Path
from uuid import uuid4

import jsonschema
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.connectors.service import ConnectorService
from app.db import Database
from app.settings import Settings
from app.skills.entities import Skill, SkillVersion
from app.skills.package import (
    ENTRY_FILE,
    SkillPackage,
    read_folder,
    read_package,
    safe_relative,
    skill_metadata,
    split_frontmatter,
)
from app.skills.schemas import SkillActionDTO, SkillDTO, SkillVersionDTO

VISIBILITIES = frozenset({'PRIVATE', 'ORG'})
MAX_ACTIONS = 64


def tags_text(value) -> str:
    """Normalize a list, a JSON array or a comma-separated string to JSON text."""
    if isinstance(value, (list, tuple)):
        items = list(value)
    else:
        text = str(value).strip()
        if not text:
            return '[]'
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = [part.strip() for part in text.split(',') if part.strip()]
        items = parsed if isinstance(parsed, list) else [parsed]
    cleaned = [str(item).strip() for item in items if str(item).strip()]
    return json.dumps(cleaned, ensure_ascii=False)


def tags_list(raw: str | None) -> list[str]:
    try:
        parsed = json.loads(raw or '[]')
    except json.JSONDecodeError:
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _metadata(raw: str | None) -> dict:
    try:
        parsed = json.loads(raw or '{}')
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def actions_list(raw: str | None) -> list[dict]:
    """Decode the immutable action snapshot; legacy rows read as an empty list."""
    try:
        parsed = json.loads(raw or '[]')
    except json.JSONDecodeError:
        return []
    return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []


class SkillService:
    def __init__(
        self, settings: Settings, database: Database, *,
        connectors: ConnectorService | None = None,
    ):
        self.settings = settings
        self.database = database
        self.root = Path(settings.skill_root)
        # Tool refs are resolved through the same connector service used at runtime, so
        # save-time and call-time authorization cannot drift apart.
        self.connectors = connectors or ConnectorService(settings, database)

    # -- DTO and access ---------------------------------------------------------------

    def dto(self, row: Skill) -> SkillDTO:
        return SkillDTO(
            id=row.id,
            name=row.name,
            title=row.title,
            description=row.description,
            version=row.version,
            entry_file=row.entry_file or ENTRY_FILE,
            license=row.license,
            tags=row.tags or '[]',
            enabled=bool(row.enabled),
            visibility=row.visibility or 'PRIVATE',
            file_count=row.file_count or 0,
            package_size=row.package_size or 0,
            oss_filename=row.oss_filename,
            local_path=(
                f'{row.id}/{row.current_version_id}' if row.current_version_id else None
            ),
            creator=row.creator,
            updater=row.updater,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def _scoped(self, db: AsyncSession, principal: Principal, skill_id: str):
        return await db.scalar(select(Skill).where(
            Skill.id == skill_id,
            Skill.organization_id == principal.organization_id,
        ))

    async def _require(
        self, db: AsyncSession, principal: Principal, skill_id: str,
    ) -> tuple[str, Skill]:
        user_id = _user(principal)
        row = await self._scoped(db, principal, skill_id)
        if row is None:
            raise PlatformError('COMMON_404', '技能不存在', 404)
        return user_id, row

    async def load_visible(
        self, db: AsyncSession, principal: Principal, skill_id: str,
    ) -> Skill:
        user_id, row = await self._require(db, principal, skill_id)
        if row.owner_id != user_id and row.visibility != 'ORG':
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def load_owned(
        self, db: AsyncSession, principal: Principal, skill_id: str,
    ) -> Skill:
        user_id, row = await self._require(db, principal, skill_id)
        if row.owner_id != user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        return row

    async def list(self, db: AsyncSession, principal: Principal) -> list[Skill]:
        user_id = _user(principal)
        rows = await db.scalars(select(Skill).where(
            Skill.organization_id == principal.organization_id,
            or_(Skill.owner_id == user_id, Skill.visibility == 'ORG'),
        ).order_by(Skill.create_time.desc(), Skill.id))
        return list(rows)

    # -- install ----------------------------------------------------------------------

    async def install_package(
        self, db: AsyncSession, principal: Principal, data: bytes,
        filename: str | None = None, fallback_tags: list[str] | None = None,
    ) -> Skill:
        package = read_package(data, self.settings, fallback_tags)
        return await self._install(db, principal, package, filename)

    async def install_folder(
        self, db: AsyncSession, principal: Principal, items: list[tuple[str, bytes]],
        filename: str | None = None, fallback_tags: list[str] | None = None,
    ) -> Skill:
        package = read_folder(items, self.settings, fallback_tags)
        return await self._install(db, principal, package, filename)

    async def _install(
        self, db: AsyncSession, principal: Principal, package: SkillPackage,
        filename: str | None,
    ) -> Skill:
        owner_id = _user(principal)
        metadata = package.metadata
        now = now_ms()
        skill = Skill(
            organization_id=principal.organization_id,
            owner_id=owner_id,
            name=metadata['name'],
            title=metadata['title'],
            description=metadata['description'],
            version=metadata['version'],
            entry_file=package.entry_file,
            license=metadata['license'],
            tags=json.dumps(metadata['tags'], ensure_ascii=False),
            enabled=True,
            visibility='PRIVATE',
            file_count=len(package.files),
            package_size=package.package_size,
            oss_filename=filename,
            source=package.source,
            creator=principal.subject_id,
            updater=principal.subject_id,
            create_time=now,
            update_time=now,
        )
        db.add(skill)
        await db.flush()

        version = await self._new_version(
            db, skill, _populate(package.files), metadata,
            package.source, package.package_size,
        )
        skill.current_version_id = version.id
        await db.flush()
        return skill

    # -- versions and workspace -------------------------------------------------------

    def _version_dir(self, version: SkillVersion) -> Path:
        root = self.root.resolve()
        base = (self.root / version.workspace_path).resolve()
        if base != root and root not in base.parents:
            raise PlatformError('SKILL_STORAGE_INVALID', '技能工作区路径不合法', 500)
        if not base.is_dir():
            raise PlatformError('SKILL_STORAGE_MISSING', '技能文件缺失', 500)
        return base

    def _commit_workspace(self, skill_id: str, version_id: str, populate) -> tuple[int, int]:
        tmp_root = self.root / '.tmp'
        tmp = tmp_root / uuid4().hex
        try:
            tmp.mkdir(parents=True, exist_ok=False)
            populate(tmp)
            file_count, total = _stats(tmp)
            parent = self.root / skill_id
            parent.mkdir(parents=True, exist_ok=True)
            os.replace(tmp, parent / version_id)
            return file_count, total
        except OSError as exc:
            raise PlatformError('SKILL_STORAGE_ERROR', '技能文件写入失败', 500) from exc
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)

    async def _new_version(
        self, db: AsyncSession, skill: Skill, populate, metadata: dict,
        source: str, package_size: int, actions: list[dict] | None = None,
    ) -> SkillVersion:
        last = await db.scalar(select(func.max(SkillVersion.version_no)).where(
            SkillVersion.skill_id == skill.id,
        ))
        version_id = uuid4().hex
        file_count, total = self._commit_workspace(skill.id, version_id, populate)
        # An install carries the archive size; an edit has no archive and reports the
        # unpacked snapshot size instead.
        size = package_size or total
        version = SkillVersion(
            organization_id=skill.organization_id,
            id=version_id,
            skill_id=skill.id,
            version_no=(last or 0) + 1,
            workspace_path=f'{skill.id}/{version_id}',
            entry_file=skill.entry_file or ENTRY_FILE,
            metadata_json=json.dumps(metadata, ensure_ascii=False),
            actions_json=json.dumps(actions or [], ensure_ascii=False),
            source=source,
            file_count=file_count,
            package_size=size,
            creator=skill.updater,
            create_time=now_ms(),
        )
        db.add(version)
        await db.flush()
        return version

    @staticmethod
    def version_dto(version: SkillVersion) -> SkillVersionDTO:
        return SkillVersionDTO(
            id=version.id,
            skill_id=version.skill_id,
            version_no=version.version_no,
            entry_file=version.entry_file or ENTRY_FILE,
            source=version.source,
            actions=[
                SkillActionDTO(**item) for item in actions_list(version.actions_json)
            ],
            create_time=version.create_time,
        )

    async def _validate_actions(
        self, db: AsyncSession, principal: Principal, actions: list[dict],
    ) -> list[dict]:
        """Validate every action before a new immutable version is written.

        A toolRef must resolve to an enabled, authorized tool of the same organization;
        the schema must be a valid JSON Schema object; names are unique. WRITE actions
        are pinned to ``approvalRequired`` regardless of what the caller sent.
        """
        if len(actions) > MAX_ACTIONS:
            raise PlatformError(
                'SKILL_ACTION_LIMIT', f'action 数量不能超过 {MAX_ACTIONS}', 400,
            )
        validated: list[dict] = []
        names: set[str] = set()
        for raw in actions:
            name = str(raw.get('name') or '').strip()
            if not name:
                raise PlatformError('SKILL_ACTION_NAME_INVALID', 'action 名称不能为空', 400)
            if name in names:
                raise PlatformError(
                    'SKILL_ACTION_NAME_CONFLICT', f'action 名称重复：{name}', 409,
                )
            names.add(name)
            schema = raw.get('input_schema')
            if not isinstance(schema, dict):
                raise PlatformError(
                    'SKILL_ACTION_SCHEMA_INVALID', f'action {name} 的 inputSchema 不合法', 400,
                )
            try:
                jsonschema.Draft202012Validator.check_schema(schema)
            except jsonschema.SchemaError as exc:
                raise PlatformError(
                    'SKILL_ACTION_SCHEMA_INVALID', f'action {name} 的 inputSchema 不合法', 400,
                ) from exc
            if schema.get('type') not in (None, 'object'):
                raise PlatformError(
                    'SKILL_ACTION_SCHEMA_INVALID',
                    f'action {name} 的 inputSchema 必须是 object', 400,
                )
            tool_ref = str(raw.get('tool_ref') or '').strip()
            if not tool_ref:
                raise PlatformError('SKILL_ACTION_TOOL_REF_INVALID', 'toolRef 不能为空', 400)
            snapshot = await self.connectors.validate_tool_ref(db, principal, tool_ref)
            validated.append({
                'name': name,
                'description': str(raw.get('description') or ''),
                'input_schema': schema,
                'tool_ref': tool_ref,
                'approval_required': (
                    bool(raw.get('approval_required'))
                    or bool(snapshot['approval_required'])
                    or snapshot['side_effect_class'] == 'WRITE'
                ),
            })
        return validated

    async def append_version(
        self, db: AsyncSession, principal: Principal, skill_id: str, actions: list[dict],
    ) -> SkillVersion:
        """Append an action snapshot as a new immutable version.

        The workspace is copied byte-for-byte; the previous version (files and actions)
        is never mutated, so a run pinned to it keeps its exact tool surface.
        """
        row = await self.load_owned(db, principal, skill_id)
        validated = await self._validate_actions(db, principal, actions)
        current = await self._current_version(db, row)
        source_dir = self._version_dir(current)
        metadata = _metadata(current.metadata_json)

        def populate(tmp: Path) -> None:
            shutil.copytree(source_dir, tmp, dirs_exist_ok=True)

        version = await self._new_version(
            db, row, populate, metadata, current.source, 0, actions=validated,
        )
        row.current_version_id = version.id
        row.file_count = version.file_count
        row.package_size = version.package_size
        row.updater = principal.subject_id
        await db.flush()
        return version

    async def actions_of(
        self, db: AsyncSession, principal: Principal, skill_id: str, version_no: int,
    ) -> list[SkillActionDTO]:
        await self.load_visible(db, principal, skill_id)
        version = await db.scalar(select(SkillVersion).where(
            SkillVersion.skill_id == skill_id,
            SkillVersion.version_no == version_no,
        ))
        if version is None:
            raise PlatformError('SKILL_VERSION_NOT_FOUND', '技能版本不存在', 404)
        return [SkillActionDTO(**item) for item in actions_list(version.actions_json)]

    # -- update / delete --------------------------------------------------------------

    async def update(
        self, db: AsyncSession, principal: Principal, skill_id: str, values: dict,
    ) -> Skill:
        row = await self.load_owned(db, principal, skill_id)
        if 'name' in values and values['name'] is not None:
            name = str(values['name']).strip()
            if not name:
                raise PlatformError('COMMON_400', 'name 不能为空', 400)
            row.name = name[:100]
        for field in ('title', 'description', 'license', 'version'):
            if field in values:
                value = values[field]
                setattr(row, field, str(value).strip() or None if value is not None else None)
        if 'tags' in values and values['tags'] is not None:
            row.tags = tags_text(values['tags'])
        if 'enabled' in values and values['enabled'] is not None:
            row.enabled = bool(values['enabled'])
        if 'visibility' in values and values['visibility'] is not None:
            visibility = str(values['visibility']).strip().upper()
            if visibility not in VISIBILITIES:
                raise PlatformError('COMMON_400', f'未知可见范围 {visibility}', 400)
            row.visibility = visibility
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def delete(self, db: AsyncSession, principal: Principal, skill_id: str) -> bool:
        row = await self.load_owned(db, principal, skill_id)
        await db.execute(delete(SkillVersion).where(SkillVersion.skill_id == row.id))
        await db.delete(row)
        await db.flush()
        shutil.rmtree(self.root / row.id, ignore_errors=True)
        return True

    # -- files ------------------------------------------------------------------------

    async def _current_version(
        self, db: AsyncSession, row: Skill,
    ) -> SkillVersion:
        version = (
            await db.get(SkillVersion, row.current_version_id)
            if row.current_version_id else None
        )
        if version is None or version.skill_id != row.id:
            raise PlatformError('SKILL_STORAGE_MISSING', '技能文件缺失', 500)
        return version

    async def files(
        self, db: AsyncSession, principal: Principal, skill_id: str,
    ) -> list[dict]:
        row = await self.load_visible(db, principal, skill_id)
        version = await self._current_version(db, row)
        return _tree(self._version_dir(version))

    async def read_file(
        self, db: AsyncSession, principal: Principal, skill_id: str, path: str | None,
    ) -> dict:
        row = await self.load_visible(db, principal, skill_id)
        version = await self._current_version(db, row)
        relative = (path or version.entry_file or ENTRY_FILE).strip()
        target = _resolve(self._version_dir(version), relative)
        if not target.is_file():
            raise PlatformError('SKILL_FILE_NOT_FOUND', '技能文件不存在', 404)
        return _file_content(target, relative)

    async def write_file(
        self, db: AsyncSession, principal: Principal, skill_id: str,
        path: str, content: str,
    ) -> Skill:
        row = await self.load_owned(db, principal, skill_id)
        relative = safe_relative(path)
        if relative.endswith('/'):
            raise PlatformError('SKILL_PATH_INVALID', '技能文件路径不合法', 400)
        data = content.encode('utf-8')
        if len(data) > self.settings.skill_unpacked_max_bytes:
            raise PlatformError('SKILL_PACKAGE_TOO_LARGE', '技能文件超过大小限制', 400)
        version = await self._current_version(db, row)
        source_dir = self._version_dir(version)
        metadata = _metadata(version.metadata_json)
        if relative == (version.entry_file or ENTRY_FILE):
            try:
                text = data.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise PlatformError(
                    'SKILL_PACKAGE_INVALID', f'{ENTRY_FILE} 必须是 UTF-8 文本', 400,
                ) from exc
            parsed, _ = split_frontmatter(text)
            metadata = skill_metadata(parsed)

        def populate(tmp: Path) -> None:
            shutil.copytree(source_dir, tmp, dirs_exist_ok=True)
            target = tmp / Path(*relative.split('/'))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        new_version = await self._new_version(
            db, row, populate, metadata, version.source, 0,
            actions=actions_list(version.actions_json),
        )
        row.current_version_id = new_version.id
        row.file_count = new_version.file_count
        row.package_size = new_version.package_size
        row.name = metadata['name']
        row.title = metadata['title']
        row.description = metadata['description']
        row.version = metadata['version']
        row.license = metadata['license']
        row.tags = json.dumps(metadata['tags'], ensure_ascii=False)
        row.updater = principal.subject_id
        await db.flush()
        return row

    async def download(
        self, db: AsyncSession, principal: Principal, skill_id: str,
    ) -> tuple[Skill, bytes]:
        row = await self.load_visible(db, principal, skill_id)
        version = await self._current_version(db, row)
        base = self._version_dir(version)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            for entry in sorted(base.rglob('*')):
                if entry.is_file():
                    archive.write(entry, entry.relative_to(base).as_posix())
        return row, buffer.getvalue()

    # -- runtime ----------------------------------------------------------------------

    async def read_skill_document(
        self, principal: Principal, version_id: str, path: str | None = None,
    ) -> str:
        """Read one document from an immutable version for the skill tool."""
        async with self.database.sessions.begin() as db:
            version = await db.get(SkillVersion, version_id)
            if version is None:
                raise PlatformError('SKILL_NOT_FOUND', '技能版本不存在', 404)
            skill = await db.get(Skill, version.skill_id)
            if skill is None:
                raise PlatformError('SKILL_NOT_FOUND', '技能不存在', 404)
            await authorize(db, principal, 'use', ResourceRef('skill', skill.id))
            if not skill.enabled:
                raise PlatformError('SKILL_DISABLED', '技能未启用', 403)
            base = self._version_dir(version)
            relative = (path or version.entry_file or ENTRY_FILE).strip()
            target = _resolve(base, relative)
            if target.is_dir():
                entries = sorted(
                    target.iterdir(), key=lambda item: (item.is_file(), item.name.lower()),
                )
                listing = '\n'.join(
                    f'- {item.name}{"/" if item.is_dir() else ""}' for item in entries
                )
                return f'目录 {relative} 内容：\n{listing}'
            if not target.is_file():
                raise PlatformError('SKILL_FILE_NOT_FOUND', '技能文件不存在', 404)
            data = target.read_bytes()
            if _binary(data):
                return f'文件 {relative} 是二进制内容，无法直接读取'
            text = data.decode('utf-8')
            if relative == (version.entry_file or ENTRY_FILE):
                _, body = split_frontmatter(text)
                return body
            return text

    async def for_run(
        self, db: AsyncSession, principal: Principal, skill_ids: list[str],
    ) -> list[tuple[Skill, SkillVersion]]:
        """Resolve enabled skills for a run, re-checking use permission each time."""
        pairs: list[tuple[Skill, SkillVersion]] = []
        for skill_id in dict.fromkeys(skill_ids):
            skill = await self._scoped(db, principal, skill_id)
            if skill is None:
                raise PlatformError('AGENT_SKILL_NOT_FOUND', '技能不存在', 400)
            try:
                await authorize(db, principal, 'use', ResourceRef('skill', skill.id))
            except PlatformError as exc:
                if exc.http_status == 403:
                    raise PlatformError(
                        'AGENT_SKILL_DENIED', '无权使用智能体绑定的技能', 403,
                    ) from exc
                raise
            if not skill.enabled or not skill.current_version_id:
                continue
            version = await db.get(SkillVersion, skill.current_version_id)
            if version is not None and version.skill_id == skill.id:
                pairs.append((skill, version))
        return pairs


def _populate(files: dict[str, bytes]):
    def write(tmp: Path) -> None:
        for relative, data in files.items():
            target = tmp / Path(*relative.split('/'))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    return write


def _resolve(base: Path, relative: str) -> Path:
    safe_relative(relative)
    target = (base / Path(*relative.split('/'))).resolve()
    if target != base and base not in target.parents:
        raise PlatformError('SKILL_PATH_INVALID', '技能文件路径不合法', 400)
    return target


def _binary(data: bytes) -> bool:
    if b'\x00' in data[:8192]:
        return True
    try:
        data.decode('utf-8')
    except UnicodeDecodeError:
        return True
    return False


def _file_content(path: Path, relative: str) -> dict:
    data = path.read_bytes()
    binary = _binary(data)
    return {
        'path': relative,
        'content': None if binary else data.decode('utf-8'),
        'binary': binary,
        'size': len(data),
    }


def _stats(base: Path) -> tuple[int, int]:
    count = 0
    total = 0
    for entry in base.rglob('*'):
        if entry.is_file():
            count += 1
            total += entry.stat().st_size
    return count, total


def _tree(base: Path, prefix: str = '') -> list[dict]:
    nodes: list[dict] = []
    for entry in sorted(base.iterdir(), key=lambda item: (item.is_file(), item.name.lower())):
        relative = f'{prefix}{entry.name}'
        if entry.is_dir():
            nodes.append({
                'name': entry.name,
                'path': relative,
                'directory': True,
                'size': 0,
                'children': _tree(entry, f'{relative}/'),
            })
        else:
            nodes.append({
                'name': entry.name,
                'path': relative,
                'directory': False,
                'size': entry.stat().st_size,
                'children': [],
            })
    return nodes
