import asyncio
import hashlib
import os
import re
import unicodedata
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

from app.api.errors import PlatformError

_UNSAFE = re.compile(r'[<>:"|?*\x00-\x1f]')


def safe_filename(filename: str | None) -> str:
    """Keep only the last path component and a filesystem-safe, bounded name."""
    name = (filename or '').replace('\\', '/').rsplit('/', 1)[-1]
    name = unicodedata.normalize('NFC', name)
    name = _UNSAFE.sub('_', name).strip().strip('.')
    name = name[:120].strip()
    return name or 'file'


def file_ext(filename: str) -> str:
    suffix = Path(filename).suffix
    return suffix[1:].lower()[:20] if suffix else ''


class LocalStorage:
    """Local volume storage. Callers never supply an object key or a path."""

    platform = 'LOCAL'

    def __init__(self, root: Path):
        self.root = Path(root).expanduser().resolve()

    def new_object_key(self, filename: str) -> str:
        return f'{uuid4().hex}_{safe_filename(filename)}'

    def path_for(self, object_key: str) -> Path:
        if not object_key or object_key in {'.', '..'}:
            raise ValueError('invalid object key')
        if any(char in object_key for char in ('/', '\\', ':', '\x00')):
            raise ValueError('invalid object key')
        target = (self.root / object_key).resolve()
        if target.parent != self.root or target == self.root:
            raise ValueError('object key escapes storage root')
        return target

    def temp_path_for(self, object_key: str) -> Path:
        return self.path_for(object_key).with_name(f'.{object_key}.part')

    async def write(
        self, object_key: str, chunks: AsyncIterator[bytes], max_bytes: int,
    ) -> tuple[int, str]:
        final = self.path_for(object_key)
        temp = self.temp_path_for(object_key)
        await asyncio.to_thread(self.root.mkdir, parents=True, exist_ok=True)
        handle = await asyncio.to_thread(temp.open, 'wb')
        digest = hashlib.sha256()
        size = 0
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                size += len(chunk)
                if size > max_bytes:
                    raise PlatformError(
                        'FILE_413', f'文件不能超过 {max_bytes // (1024 * 1024)} MB', 413,
                    )
                digest.update(chunk)
                await asyncio.to_thread(handle.write, chunk)
            if size == 0:
                raise PlatformError('FILE_400', '不能上传空文件', 400)
            await asyncio.to_thread(handle.close)
            handle = None
            await asyncio.to_thread(os.replace, temp, final)
        except BaseException:
            if handle is not None:
                await asyncio.to_thread(handle.close)
            await asyncio.to_thread(temp.unlink, True)
            raise
        return size, digest.hexdigest()

    def iter_chunks(self, object_key: str, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        path = self.path_for(object_key)
        with path.open('rb') as handle:
            while chunk := handle.read(chunk_size):
                yield chunk

    def exists(self, object_key: str) -> bool:
        return self.path_for(object_key).is_file()

    def delete(self, object_key: str) -> None:
        try:
            self.path_for(object_key).unlink(missing_ok=True)
        except ValueError:
            return
