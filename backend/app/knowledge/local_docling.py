"""Optional local Docling container adapter (``LANGNEXA_LOCAL_DOCLING_URL``).

Kept separate from the existing ``DOCLING`` mode so an operator can deploy the heavy local
container without changing the default parser. The contract mirrors Docling's
``POST /v1/convert/file`` response (``document.md_content``); an unconfigured service is an
explicit failure and never falls back to another parser.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from app.api.errors import PlatformError
from app.knowledge.parsers import (
    PARSER_VERSION,
    ParsedDocument,
    ParseOptions,
    blocks_from_markdown,
)
from app.settings import Settings

LOCAL_DOCLING_VERSION = '1'


def _endpoint(settings: Settings) -> str:
    base = (settings.local_docling_url or '').strip().rstrip('/')
    if not base:
        raise PlatformError(
            'DOC_LOCAL_DOCLING_NOT_CONFIGURED', '未配置本地 Docling 服务地址', 503,
        )
    return f'{base}/v1/convert/file'


async def parse_local_docling(
    settings: Settings, *, data: bytes, filename: str,
    options: ParseOptions | None = None, client_factory=None,
) -> ParsedDocument:
    options = options or ParseOptions()
    endpoint = _endpoint(settings)
    headers: dict[str, str] = {}
    if settings.local_docling_api_key is not None:
        key = settings.local_docling_api_key.get_secret_value()
        if key:
            headers['X-Api-Key'] = key
    timeout = settings.local_docling_timeout_seconds
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
    try:
        async with factory() as client:
            response = await client.post(
                endpoint,
                files={'files': (filename, data, 'application/octet-stream')},
                headers=headers,
                timeout=timeout,
            )
    except httpx.TimeoutException as exc:
        raise PlatformError('DOC_LOCAL_DOCLING_TIMEOUT', '本地 Docling 请求超时', 504) from exc
    except httpx.TransportError as exc:
        raise PlatformError('DOC_LOCAL_DOCLING_UNAVAILABLE', '本地 Docling 服务不可用', 502) from exc

    status = response.status_code
    if status in (401, 403):
        raise PlatformError('DOC_LOCAL_DOCLING_AUTH_FAILED', '本地 Docling 认证失败', 502)
    if status == 429:
        raise PlatformError('DOC_LOCAL_DOCLING_RATE_LIMITED', '本地 Docling 请求被限流', 429)
    if status >= 400:
        raise PlatformError('DOC_LOCAL_DOCLING_UPSTREAM_ERROR', '本地 Docling 返回错误', 502)
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlatformError(
            'DOC_LOCAL_DOCLING_INVALID_RESPONSE', '本地 Docling 响应无法解析', 502,
        ) from exc

    document = payload.get('document') if isinstance(payload, dict) else None
    markdown = document.get('md_content') if isinstance(document, dict) else None
    if not isinstance(markdown, str):
        raise PlatformError(
            'DOC_LOCAL_DOCLING_INVALID_RESPONSE', '本地 Docling 响应缺少文档内容', 502,
        )
    blocks = blocks_from_markdown(markdown, options)
    if not blocks:
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return ParsedDocument(
        title=Path(filename).stem,
        blocks=blocks,
        parser_name='local-docling',
        parser_version=PARSER_VERSION,
    )
