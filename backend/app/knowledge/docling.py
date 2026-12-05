"""Document parsing across built-in parsers, Docling and legacy Office conversion.

``BUILTIN`` stays fully local. ``DOCLING`` posts the stored bytes to the configured
Docling HTTP service and maps ``md_content`` into blocks. ``AUTO`` tries Docling first and
falls back to the built-in parser only for availability, timeout and not-configured
failures, recording an explicit ``DOCLING_FALLBACK:`` warning. Credential, rate-limit,
malformed-response and empty-document failures are never hidden: a configured but broken
parser must not produce an apparently indexed empty document.

Legacy ``.doc/.xls/.ppt`` files are converted on demand through the configured
LibreOffice command into a temporary directory; without that command the request fails
with ``DOC_CONVERTER_UNAVAILABLE`` instead of pretending the file was parsed. Remote
(S3) objects are materialized in a temporary directory with their original name/suffix.
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from pathlib import Path

import httpx

from app.api.errors import PlatformError
from app.files.storage import safe_filename
from app.knowledge.parsers import (
    PARSER_VERSION,
    ParsedBlock,
    ParsedDocument,
    ParseOptions,
    parse_document,
)
from app.settings import Settings
from app.tenancy.subprocess_env import tenant_env

LegacyRunner = Callable[[list[str]], Awaitable[int]]

_LEGACY_TARGETS = {'.doc': 'docx', '.xls': 'xlsx', '.ppt': 'pptx'}
# Only parser-side availability failures fall back; content and credential failures do not.
_DOCLING_FALLBACK_CODES = frozenset({
    'DOCLING_NOT_CONFIGURED', 'DOCLING_UNAVAILABLE', 'DOCLING_TIMEOUT',
})
_BLANK_LINE = re.compile(r'\n\s*\n')


# -- storage materialization ---------------------------------------------------------


@asynccontextmanager
async def materialize_stored_object(storage, object_key: str, filename: str):
    """Yield a local path for a stored object and remove remote copies afterwards.

    Local storage is used in place. Remote storage is streamed into a temporary directory
    under ``safe_filename(filename)`` so the suffix (and therefore the parser) matches the
    original upload. The temporary directory is always removed.
    """
    path_for = getattr(storage, 'path_for', None)
    if path_for is not None:
        path = path_for(object_key)
        if not path.is_file():
            raise PlatformError('DOC_PARSE_FAILED', '文档文件不存在')
        yield path
        return

    directory = Path(tempfile.mkdtemp(prefix='langchat-doc-'))
    target = directory / safe_filename(filename)

    def download() -> None:
        with target.open('wb') as handle:
            for chunk in storage.iter_chunks(object_key):
                handle.write(chunk)

    try:
        await asyncio.to_thread(download)
        yield target
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


# -- Docling -------------------------------------------------------------------------


def _docling_endpoint(settings: Settings) -> str:
    base = (settings.docling_url or '').strip().rstrip('/')
    if not base:
        raise PlatformError('DOCLING_NOT_CONFIGURED', '未配置 Docling 服务地址', 503)
    return f'{base}/v1/convert/file'


def _raise_for_docling_status(response: httpx.Response) -> None:
    status = response.status_code
    if status in (401, 403):
        raise PlatformError('DOCLING_AUTH_FAILED', 'Docling 服务认证失败', 502)
    if status == 429:
        raise PlatformError('DOCLING_RATE_LIMITED', 'Docling 服务请求被限流', 429)
    if status >= 400:
        # The upstream body may echo the API key; never include it.
        raise PlatformError('DOCLING_UPSTREAM_ERROR', 'Docling 服务返回错误', 502)


def _docling_markdown(payload) -> str:
    document = payload.get('document') if isinstance(payload, dict) else None
    markdown = document.get('md_content') if isinstance(document, dict) else None
    if not isinstance(markdown, str):
        raise PlatformError('DOCLING_INVALID_RESPONSE', 'Docling 响应缺少文档内容', 502)
    if not markdown.strip():
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return markdown


def _docling_blocks(markdown: str, options: ParseOptions) -> list[ParsedBlock]:
    blocks: list[ParsedBlock] = []
    for number, part in enumerate(_BLANK_LINE.split(markdown), 1):
        text = part.strip()
        if text:
            blocks.append(ParsedBlock(text, {'block': number}))
    if options.max_chars > 0:
        total = 0
        trimmed: list[ParsedBlock] = []
        for block in blocks:
            if total >= options.max_chars:
                break
            remaining = options.max_chars - total
            text = block.text[:remaining]
            trimmed.append(ParsedBlock(text, block.source))
            total += len(text)
        blocks = trimmed
    return blocks


async def _docling_parse(
    settings: Settings, path: Path, filename: str, options: ParseOptions,
    client_factory,
) -> ParsedDocument:
    endpoint = _docling_endpoint(settings)
    data = await asyncio.to_thread(path.read_bytes)
    headers: dict[str, str] = {}
    if settings.docling_api_key is not None:
        key = settings.docling_api_key.get_secret_value()
        if key:
            headers['X-Api-Key'] = key
    factory = client_factory or (
        lambda: httpx.AsyncClient(timeout=settings.docling_timeout_seconds)
    )
    try:
        async with factory() as client:
            response = await client.post(
                endpoint,
                files={'files': (filename, data, 'application/octet-stream')},
                headers=headers,
                timeout=settings.docling_timeout_seconds,
            )
    except httpx.TimeoutException as exc:
        raise PlatformError('DOCLING_TIMEOUT', 'Docling 服务请求超时', 504) from exc
    except httpx.TransportError as exc:
        raise PlatformError('DOCLING_UNAVAILABLE', 'Docling 服务不可用', 502) from exc

    _raise_for_docling_status(response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlatformError(
            'DOCLING_INVALID_RESPONSE', 'Docling 返回了无法解析的响应', 502,
        ) from exc

    blocks = _docling_blocks(_docling_markdown(payload), options)
    if not blocks:
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return ParsedDocument(
        title=Path(filename).stem,
        blocks=blocks,
        parser_name='docling',
        parser_version=PARSER_VERSION,
    )


# -- mode dispatch -------------------------------------------------------------------


async def _builtin_parse(
    path: Path, options: ParseOptions,
) -> ParsedDocument:
    return await asyncio.to_thread(parse_document, path, options)


async def _parse_path(
    settings: Settings, path: Path, filename: str, options: ParseOptions,
    client_factory,
) -> ParsedDocument:
    mode = (settings.document_parser or 'BUILTIN').strip().upper()
    if mode == 'DOCLING':
        return await _docling_parse(settings, path, filename, options, client_factory)
    if mode == 'AUTO':
        try:
            return await _docling_parse(settings, path, filename, options, client_factory)
        except PlatformError as exc:
            if exc.code not in _DOCLING_FALLBACK_CODES:
                raise
            parsed = await _builtin_parse(path, options)
            return replace(parsed, warnings=[
                *parsed.warnings,
                f'DOCLING_FALLBACK: {exc.code}: {exc.message}',
            ])
    if mode != 'BUILTIN':
        raise PlatformError('DOC_PARSER_UNSUPPORTED', f'不支持的文档解析模式：{mode}', 400)
    return await _builtin_parse(path, options)


# -- legacy Office -------------------------------------------------------------------


async def convert_legacy_office(
    source: Path, *, command: str, timeout_seconds: float,
    target_suffix: str | None = None, runner: LegacyRunner | None = None,
) -> Path:
    """Convert one legacy Office file with LibreOffice and return the converted path.

    The process is only started when ``command`` is configured; the converted file lives
    in a fresh temporary directory owned by the caller. A missing output is a failure even
    when the process exits zero.
    """
    argv_prefix = shlex.split(command or '')
    if not argv_prefix:
        raise PlatformError(
            'DOC_CONVERTER_UNAVAILABLE', '未配置旧版 Office 转换命令', 503,
        )
    suffix = (
        target_suffix or _LEGACY_TARGETS.get(source.suffix.lower(), 'docx')
    ).lstrip('.').lower()
    outdir = Path(tempfile.mkdtemp(prefix='langchat-office-'))
    argv = [
        *argv_prefix, '--headless', '--convert-to', suffix,
        '--outdir', str(outdir), str(source),
    ]

    async def run_default(_argv: list[str]) -> int:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, **tenant_env()},
            )
        except OSError as exc:
            raise PlatformError(
                'DOC_CONVERSION_FAILED', '旧版 Office 转换命令无法执行', 502,
            ) from exc
        try:
            return await asyncio.wait_for(process.wait(), timeout=timeout_seconds)
        except TimeoutError as exc:
            process.kill()
            with suppress(ProcessLookupError):
                await process.wait()
            raise PlatformError(
                'DOC_CONVERSION_FAILED', '旧版 Office 文档转换超时', 504,
            ) from exc

    try:
        code = await (runner or run_default)(argv)
    except BaseException:
        await asyncio.to_thread(shutil.rmtree, outdir, ignore_errors=True)
        raise
    if code != 0:
        await asyncio.to_thread(shutil.rmtree, outdir, ignore_errors=True)
        raise PlatformError(
            'DOC_CONVERSION_FAILED', '旧版 Office 文档转换失败', 502,
        )

    expected = outdir / f'{source.stem}.{suffix}'
    if expected.is_file():
        return expected
    # LibreOffice may sanitize the output stem; any file with the target suffix is ours.
    candidates = sorted(outdir.glob(f'*.{suffix}'))
    if candidates:
        return candidates[0]
    await asyncio.to_thread(shutil.rmtree, outdir, ignore_errors=True)
    raise PlatformError(
        'DOC_CONVERSION_FAILED', '旧版 Office 文档转换没有产生输出', 502,
    )


async def _parse_legacy(
    settings: Settings, path: Path, filename: str, suffix: str,
    options: ParseOptions, client_factory,
) -> ParsedDocument:
    command = (settings.office_converter_command or '').strip()
    if not command:
        raise PlatformError(
            'DOC_CONVERTER_UNAVAILABLE',
            '旧版 Office 文档需要配置 LibreOffice 转换命令',
            503,
        )
    converted = await convert_legacy_office(
        path,
        command=command,
        timeout_seconds=settings.office_conversion_timeout_seconds,
        target_suffix=_LEGACY_TARGETS[suffix],
    )
    try:
        upload_name = Path(filename).with_suffix(converted.suffix).name
        return await _parse_path(
            settings, converted, upload_name, options, client_factory,
        )
    finally:
        converted.unlink(missing_ok=True)
        await asyncio.to_thread(shutil.rmtree, converted.parent, ignore_errors=True)


# -- public entry point --------------------------------------------------------------


async def parse_local_file(
    settings: Settings, path: Path, filename: str,
    options: ParseOptions | None = None, client_factory=None,
) -> ParsedDocument:
    """Parse an already-materialized file with the configured built-in/Docling mode.

    ``ingest`` uses this when it must hold the bytes for a possible OCR fallback; the
    stored-object entry point below uses the same code path.
    """
    options = options or ParseOptions()
    suffix = path.suffix.lower()
    if suffix in _LEGACY_TARGETS:
        parsed = await _parse_legacy(
            settings, path, filename, suffix, options, client_factory,
        )
    else:
        parsed = await _parse_path(
            settings, path, filename, options, client_factory,
        )
    return replace(parsed, title=Path(filename).stem)


async def parse_stored_document(
    settings: Settings, storage, *, object_key: str, filename: str,
    options: ParseOptions | None = None, client_factory=None,
) -> ParsedDocument:
    """Parse one stored object according to the configured parser mode.

    The document title always comes from the original filename, never from the storage
    object key (which carries a UUID prefix) or the temporary conversion output.
    """
    options = options or ParseOptions()
    async with materialize_stored_object(storage, object_key, filename) as path:
        return await parse_local_file(settings, path, filename, options, client_factory)
