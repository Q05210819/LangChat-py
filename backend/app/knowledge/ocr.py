"""Optional OCR adapters used only when a document has no text layer.

Two profiles are accepted: ``PADDLEOCR_V1`` (``LANGCHAT_OCR_URL``) and ``REMOTE_OCR_V1``
(``LANGCHAT_REMOTE_OCR_URL``). Both post the original bytes to ``POST {base}/v1/ocr`` and
expect ``{"text": "..."}`` or ``{"blocks": [{"text": "..."}]}``. An unconfigured profile is
an explicit failure, never a silent fallback to the built-in parser: a scanned document
that could not be OCRed must not become an apparently indexed empty document.

No credentials are logged; the upstream body is never echoed because it may contain one.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.api.errors import PlatformError
from app.knowledge.parsers import ParsedBlock, ParseOptions, blocks_from_markdown
from app.settings import Settings

OCR_PROFILES = frozenset({'NONE', 'PADDLEOCR_V1', 'REMOTE_OCR_V1'})
OCR_VERSION = '1'


@dataclass(frozen=True)
class OcrResult:
    text: str
    blocks: list[ParsedBlock]
    engine: str


def _service(settings: Settings, profile: str) -> tuple[str, str | None, float]:
    if profile == 'PADDLEOCR_V1':
        url = (settings.ocr_url or '').strip().rstrip('/')
        key = settings.ocr_api_key
        timeout = settings.ocr_timeout_seconds
        name = 'PADDLEOCR_V1'
    elif profile == 'REMOTE_OCR_V1':
        url = (settings.remote_ocr_url or '').strip().rstrip('/')
        key = settings.remote_ocr_api_key
        timeout = settings.remote_ocr_timeout_seconds
        name = 'REMOTE_OCR_V1'
    else:
        raise PlatformError(
            'DOC_OCR_PROFILE_UNSUPPORTED', f'不支持的 OCR 配置：{profile}', 400,
        )
    if not url:
        raise PlatformError(
            'DOC_OCR_NOT_CONFIGURED', f'{name} 未配置服务地址，无法执行 OCR', 503,
        )
    secret = key.get_secret_value() if key is not None else None
    return f'{url}/v1/ocr', secret, timeout


def _text_from_payload(payload) -> str:
    if not isinstance(payload, dict):
        raise PlatformError('DOC_OCR_INVALID_RESPONSE', 'OCR 响应格式不正确', 502)
    text = payload.get('text')
    if isinstance(text, str):
        return text
    blocks = payload.get('blocks')
    if isinstance(blocks, list):
        parts = [
            block.get('text') for block in blocks
            if isinstance(block, dict) and isinstance(block.get('text'), str)
        ]
        return '\n\n'.join(part for part in parts if part.strip())
    raise PlatformError('DOC_OCR_INVALID_RESPONSE', 'OCR 响应缺少文本内容', 502)


async def run_ocr(
    settings: Settings, *, profile: str, data: bytes, filename: str,
    options: ParseOptions | None = None, client_factory=None,
) -> OcrResult:
    """Run OCR for one stored file. Every failure is a ``PlatformError``, never ``''``."""
    endpoint, api_key, timeout = _service(settings, profile)
    headers: dict[str, str] = {}
    if api_key:
        headers['X-Api-Key'] = api_key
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
        raise PlatformError('DOC_OCR_TIMEOUT', 'OCR 服务请求超时', 504) from exc
    except httpx.TransportError as exc:
        raise PlatformError('DOC_OCR_UNAVAILABLE', 'OCR 服务不可用', 502) from exc

    status = response.status_code
    if status in (401, 403):
        raise PlatformError('DOC_OCR_AUTH_FAILED', 'OCR 服务认证失败', 502)
    if status == 429:
        raise PlatformError('DOC_OCR_RATE_LIMITED', 'OCR 服务请求被限流', 429)
    if status >= 400:
        raise PlatformError('DOC_OCR_UPSTREAM_ERROR', 'OCR 服务返回错误', 502)
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlatformError('DOC_OCR_INVALID_RESPONSE', 'OCR 返回了无法解析的响应', 502) from exc

    text = _text_from_payload(payload)
    blocks = blocks_from_markdown(text, options)
    if not blocks or not any(block.text.strip() for block in blocks):
        raise PlatformError('DOC_OCR_EMPTY', 'OCR 未识别出任何文本', 422)
    return OcrResult(
        text='\n\n'.join(block.text for block in blocks),
        blocks=blocks,
        engine=profile,
    )
