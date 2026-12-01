"""Skill package parsing and path safety.

A package is rejected unless every entry is a relative POSIX path without ``..``, drive
letters, backslashes or NUL bytes, and every file is a regular file (links are refused).
Root detection requires ``SKILL.md`` either at the archive root or inside exactly one
top-level directory. Size and file-count limits are enforced from both the declared and
the actually-read bytes, so a lying zip header cannot bypass the unpacked budget.
"""

from __future__ import annotations

import io
import re
import stat
import zipfile
from dataclasses import dataclass

from app.api.errors import PlatformError
from app.settings import Settings

ENTRY_FILE = 'SKILL.md'
_DRIVE = re.compile(r'^[A-Za-z]:')


@dataclass(frozen=True)
class SkillPackage:
    files: dict[str, bytes]
    metadata: dict
    entry_file: str = ENTRY_FILE
    source: str = 'ZIP'
    package_size: int = 0


def _invalid(message: str) -> PlatformError:
    return PlatformError('SKILL_PACKAGE_INVALID', message, 400)


def safe_relative(name: str) -> str:
    """Validate one archive-relative path and return it unchanged."""
    if not name or '\x00' in name:
        raise PlatformError('SKILL_PATH_INVALID', '技能文件路径不合法', 400)
    if '\\' in name:
        raise PlatformError('SKILL_PATH_INVALID', '技能文件路径不能包含反斜杠', 400)
    if name.startswith('/') or _DRIVE.match(name):
        raise PlatformError('SKILL_PATH_INVALID', '技能文件路径必须是相对路径', 400)
    parts = name.split('/')
    if any(part in ('', '.', '..') for part in parts):
        raise PlatformError('SKILL_PATH_INVALID', '技能文件路径不能包含 .. 或空段', 400)
    return name


def _package_path(name: str) -> str:
    """Archive entries are package content, so unsafe names are a package error."""
    try:
        return safe_relative(name)
    except PlatformError as exc:
        raise _invalid('技能包包含不安全的文件路径') from exc


def _scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def split_frontmatter(text: str) -> tuple[dict, str]:
    """Return (metadata, body); a missing or unclosed block yields ({}, text)."""
    stripped = text.lstrip('﻿')
    lines = stripped.splitlines(keepends=True)
    if not lines or lines[0].strip() != '---':
        return {}, text
    end = None
    for index in range(1, len(lines)):
        if lines[index].strip() in ('---', '...'):
            end = index
            break
    if end is None:
        return {}, text
    return _parse_block(lines[1:end]), ''.join(lines[end + 1:])


def _parse_block(lines: list[str]) -> dict:
    meta: dict = {}
    current: str | None = None
    for raw in lines:
        line = raw.rstrip('\r\n')
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line[:1] in (' ', '\t') and line.strip().startswith('-'):
            if current is not None:
                meta.setdefault(current, [])
                if isinstance(meta[current], list):
                    meta[current].append(_scalar(line.strip()[1:]))
            continue
        if ':' not in line:
            continue
        key, value = line.split(':', 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if not value:
            meta[key] = []
        elif value.startswith('[') and value.endswith(']'):
            inner = value[1:-1].strip()
            meta[key] = [_scalar(part) for part in inner.split(',') if part.strip()]
        else:
            meta[key] = _scalar(value)
        current = key
    return meta


def skill_metadata(meta: dict, fallback_tags: list[str] | None = None) -> dict:
    name = str(meta.get('name') or '').strip()
    if not name:
        raise _invalid('SKILL.md 的 frontmatter 缺少 name')
    tags = meta.get('tags')
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, list):
        tags = []
    tags = [str(tag).strip() for tag in tags if str(tag).strip()]
    if not tags and fallback_tags:
        tags = list(fallback_tags)
    return {
        'name': name,
        'title': str(meta.get('title') or '').strip() or name,
        'description': str(meta.get('description') or '').strip() or None,
        'version': str(meta.get('version') or '').strip() or None,
        'license': str(meta.get('license') or '').strip() or None,
        'tags': tags,
    }


def _root_prefix(paths: list[str]) -> str:
    if ENTRY_FILE in paths:
        return ''
    tops = {path.split('/', 1)[0] for path in paths}
    if len(tops) == 1:
        top = tops.pop()
        if f'{top}/{ENTRY_FILE}' in paths:
            return f'{top}/'
    raise _invalid(f'技能包根目录必须包含 {ENTRY_FILE}')


def _strip_root(files: dict[str, bytes]) -> dict[str, bytes]:
    prefix = _root_prefix(list(files))
    if not prefix:
        return files
    return {path[len(prefix):]: data for path, data in files.items()}


def _metadata_from(files: dict[str, bytes], fallback_tags: list[str] | None = None) -> dict:
    try:
        text = files[ENTRY_FILE].decode('utf-8')
    except (KeyError, UnicodeDecodeError) as exc:
        raise _invalid(f'{ENTRY_FILE} 必须是 UTF-8 文本') from exc
    meta, _ = split_frontmatter(text)
    return skill_metadata(meta, fallback_tags)


def read_package(
    data: bytes, settings: Settings, fallback_tags: list[str] | None = None,
) -> SkillPackage:
    if not data:
        raise _invalid('技能包为空')
    if len(data) > settings.skill_archive_max_bytes:
        raise PlatformError('SKILL_PACKAGE_TOO_LARGE', '技能压缩包超过大小限制', 400)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise _invalid('技能包不是有效的 zip 文件') from exc

    files: dict[str, bytes] = {}
    declared_total = 0
    with archive:
        for info in archive.infolist():
            if info.is_dir():
                _package_path(info.filename.rstrip('/'))
                continue
            mode = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise _invalid('技能包不能包含符号链接')
            path = _package_path(info.filename)
            if path in files:
                raise _invalid(f'技能包包含重复文件 {path}')
            declared_total += max(0, info.file_size)
            if declared_total > settings.skill_unpacked_max_bytes:
                raise PlatformError('SKILL_PACKAGE_TOO_LARGE', '技能解压后超过大小限制', 400)
            if len(files) >= settings.skill_max_files:
                raise PlatformError('SKILL_PACKAGE_TOO_MANY_FILES', '技能文件数超过限制', 400)
            files[path] = _read_member(archive, info, settings)

    files = _strip_root(files)
    metadata = _metadata_from(files, fallback_tags)
    return SkillPackage(
        files=files, metadata=metadata, source='ZIP', package_size=len(data),
    )


def _read_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo, settings: Settings) -> bytes:
    chunks: list[bytes] = []
    read = 0
    try:
        with archive.open(info) as handle:
            while chunk := handle.read(65536):
                read += len(chunk)
                if read > settings.skill_unpacked_max_bytes:
                    raise PlatformError(
                        'SKILL_PACKAGE_TOO_LARGE', '技能解压后超过大小限制', 400,
                    )
                chunks.append(chunk)
    except (RuntimeError, NotImplementedError) as exc:
        raise _invalid('技能包文件无法解压') from exc
    return b''.join(chunks)


def read_folder(
    items: list[tuple[str, bytes]], settings: Settings,
    fallback_tags: list[str] | None = None,
) -> SkillPackage:
    if not items:
        raise _invalid('技能文件夹为空')
    files: dict[str, bytes] = {}
    total = 0
    for raw_path, data in items:
        path = _package_path(raw_path)
        if path in files:
            raise _invalid(f'技能文件夹包含重复文件 {path}')
        total += len(data)
        if total > settings.skill_unpacked_max_bytes:
            raise PlatformError('SKILL_PACKAGE_TOO_LARGE', '技能文件总大小超过限制', 400)
        if len(files) >= settings.skill_max_files:
            raise PlatformError('SKILL_PACKAGE_TOO_MANY_FILES', '技能文件数超过限制', 400)
        files[path] = data
    files = _strip_root(files)
    try:
        text = files[ENTRY_FILE].decode('utf-8')
    except (KeyError, UnicodeDecodeError) as exc:
        raise _invalid(f'{ENTRY_FILE} 必须是 UTF-8 文本') from exc
    meta, _ = split_frontmatter(text)
    metadata = skill_metadata(meta, fallback_tags)
    return SkillPackage(
        files=files, metadata=metadata, source='FOLDER', package_size=total,
    )
