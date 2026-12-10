"""Optional MinerU adapter (``LANGNEXA_MINERU_URL``).

Posts the original bytes to ``POST {base}/v1/parse`` and accepts ``{"markdown": ...}`` or
``{"content": ...}`` (optionally nested under ``data``). MinerU deployments vary in their
response shape, so only these two documented keys are read; anything else is an explicit
invalid-response failure rather than an empty success. Unconfigured means failure, never a
fallback.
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

MINERU_VERSION = '1'


def _endpoint(settings: Settings) -> str:
    base = (settings.mineru_url or '').strip().rstrip('/')
    if not base:
        raise PlatformError('DOC_MINERU_NOT_CONFIGURED', '未配置 MinerU 服务地址', 503)
    return f'{base}/v1/parse'


def _markdown(payload) -> str:
    if not isinstance(payload, dict):
        raise PlatformError('DOC_MINERU_INVALID_RESPONSE', 'MinerU 响应格式不正确', 502)
    data = payload.get('data')
    candidates = [payload, data] if isinstance(data, dict) else [payload]
    for candidate in candidates:
        for key in ('markdown', 'content'):
            value = candidate.get(key)
            if isinstance(value, str):
                return value
    raise PlatformError('DOC_MINERU_INVALID_RESPONSE', 'MinerU 响应缺少文档内容', 502)


async def parse_mineru(
    settings: Settings, *, data: bytes, filename: str,
    options: ParseOptions | None = None, client_factory=None,
) -> ParsedDocument:
    options = options or ParseOptions()
    endpoint = _endpoint(settings)
    headers: dict[str, str] = {}
    if settings.mineru_api_key is not None:
        key = settings.mineru_api_key.get_secret_value()
        if key:
            headers['X-Api-Key'] = key
    timeout = settings.mineru_timeout_seconds
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
    try:
        async with factory() as client:
            response = await client.post(
                endpoint,
                files={'file': (filename, data, 'application/octet-stream')},
                headers=headers,
                timeout=timeout,
            )
    except httpx.TimeoutException as exc:
        raise PlatformError('DOC_MINERU_TIMEOUT', 'MinerU 请求超时', 504) from exc
    except httpx.TransportError as exc:
        raise PlatformError('DOC_MINERU_UNAVAILABLE', 'MinerU 服务不可用', 502) from exc

    status = response.status_code
    if status in (401, 403):
        raise PlatformError('DOC_MINERU_AUTH_FAILED', 'MinerU 认证失败', 502)
    if status == 429:
        raise PlatformError('DOC_MINERU_RATE_LIMITED', 'MinerU 请求被限流', 429)
    if status >= 400:
        raise PlatformError('DOC_MINERU_UPSTREAM_ERROR', 'MinerU 返回错误', 502)
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlatformError('DOC_MINERU_INVALID_RESPONSE', 'MinerU 响应无法解析', 502) from exc

    blocks = blocks_from_markdown(_markdown(payload), options)
    if not blocks:
        raise PlatformError('DOC_NO_TEXT', '文档不包含可索引的文本')
    return ParsedDocument(
        title=Path(filename).stem,
        blocks=blocks,
        parser_name='mineru',
        parser_version=PARSER_VERSION,
    )
