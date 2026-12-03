"""Optional reranking of already-authorized retrieval candidates.

The caller only ever passes candidates that survived the knowledge authorization and
visibility filters, so the reranker can never widen reach. ``OFF`` skips the call;
``OPTIONAL`` may skip on failure (the caller emits ``retrieval.degraded``); ``REQUIRED``
turns any failure into an error. An unconfigured service is an explicit failure rather
than an implicit skip so a REQUIRED profile cannot silently degrade.
"""

from __future__ import annotations

import httpx

from app.api.errors import PlatformError
from app.settings import Settings

RERANKER_MODES = frozenset({'OFF', 'OPTIONAL', 'REQUIRED'})


def _endpoint(settings: Settings) -> str:
    base = (settings.reranker_url or '').strip().rstrip('/')
    if not base:
        raise PlatformError(
            'RETRIEVAL_RERANKER_NOT_CONFIGURED', '未配置重排序服务地址', 503,
        )
    return f'{base}/v1/rerank'


async def rerank(
    settings: Settings, *, query: str, documents: list[str], model_id: str | None = None,
    client_factory=None,
) -> list[float]:
    """Return one relevance score per document, in input order.

    The upstream ``results`` array may arrive in any order; indices are validated so a
    malformed response can never silently assign a score to the wrong segment.
    """
    if not documents:
        return []
    endpoint = _endpoint(settings)
    model = (model_id or settings.reranker_model_id or '').strip()
    if not model:
        raise PlatformError(
            'RETRIEVAL_RERANKER_NOT_CONFIGURED', '未配置重排序模型', 503,
        )
    headers: dict[str, str] = {}
    if settings.reranker_api_key is not None:
        key = settings.reranker_api_key.get_secret_value()
        if key:
            headers['X-Api-Key'] = key
    timeout = settings.reranker_timeout_seconds
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=timeout))
    try:
        async with factory() as client:
            response = await client.post(
                endpoint,
                json={'model': model, 'query': query, 'documents': documents},
                headers=headers,
                timeout=timeout,
            )
    except httpx.TimeoutException as exc:
        raise PlatformError('RETRIEVAL_RERANKER_TIMEOUT', '重排序服务请求超时', 504) from exc
    except httpx.TransportError as exc:
        raise PlatformError('RETRIEVAL_RERANKER_UNAVAILABLE', '重排序服务不可用', 502) from exc

    status = response.status_code
    if status in (401, 403):
        raise PlatformError('RETRIEVAL_RERANKER_AUTH_FAILED', '重排序服务认证失败', 502)
    if status == 429:
        raise PlatformError('RETRIEVAL_RERANKER_RATE_LIMITED', '重排序服务请求被限流', 429)
    if status >= 400:
        raise PlatformError('RETRIEVAL_RERANKER_UPSTREAM_ERROR', '重排序服务返回错误', 502)
    try:
        payload = response.json()
    except ValueError as exc:
        raise PlatformError(
            'RETRIEVAL_RERANKER_INVALID_RESPONSE', '重排序响应无法解析', 502,
        ) from exc

    results = payload.get('results') if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise PlatformError(
            'RETRIEVAL_RERANKER_INVALID_RESPONSE', '重排序响应缺少 results', 502,
        )
    scores: list[float | None] = [None] * len(documents)
    for item in results:
        if not isinstance(item, dict):
            raise PlatformError(
                'RETRIEVAL_RERANKER_INVALID_RESPONSE', '重排序结果格式不正确', 502,
            )
        index = item.get('index')
        score = item.get('relevance_score', item.get('score'))
        if (
            not isinstance(index, int) or isinstance(index, bool)
            or index < 0 or index >= len(documents)
            or not isinstance(score, (int, float)) or isinstance(score, bool)
        ):
            raise PlatformError(
                'RETRIEVAL_RERANKER_INVALID_RESPONSE', '重排序结果索引或分值不合法', 502,
            )
        scores[index] = float(score)
    if any(score is None for score in scores):
        raise PlatformError(
            'RETRIEVAL_RERANKER_INVALID_RESPONSE', '重排序结果未覆盖全部候选', 502,
        )
    return [float(score) for score in scores]
