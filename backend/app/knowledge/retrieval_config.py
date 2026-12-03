"""Validation/serialization of ``aigc_knowledge.retrieval_config_json``.

A NULL config keeps the phase-1 vector-only behaviour. An explicit config is validated on
write and again on read: a stored unknown profile is ``RETRIEVAL_PROFILE_UNSUPPORTED``
instead of being silently treated as vector-only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.api.errors import PlatformError

PROFILES = frozenset({'VECTOR_ONLY', 'HYBRID_REQUIRED', 'HYBRID_DEGRADED'})
RERANKER_MODES = frozenset({'OFF', 'OPTIONAL', 'REQUIRED'})


@dataclass(frozen=True)
class RetrievalConfig:
    profile: str
    top_k: int
    rrf_k: int
    reranker_mode: str
    reranker_model_id: str | None

    @property
    def hybrid(self) -> bool:
        return self.profile in {'HYBRID_REQUIRED', 'HYBRID_DEGRADED'}


def default_config(*, top_k: int, rrf_k: int) -> RetrievalConfig:
    return RetrievalConfig(
        profile='VECTOR_ONLY', top_k=top_k, rrf_k=rrf_k,
        reranker_mode='OFF', reranker_model_id=None,
    )


def _int(value, name: str, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise PlatformError(
            'COMMON_400', f'{name} 必须是 {low} 到 {high} 之间的整数', 400,
        )
    return value


def parse_config(
    raw: str | None, *, default_top_k: int = 5, default_rrf_k: int = 60,
) -> RetrievalConfig:
    if raw is None or not str(raw).strip():
        return default_config(top_k=default_top_k, rrf_k=default_rrf_k)
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise PlatformError(
            'RETRIEVAL_PROFILE_UNSUPPORTED', '知识库检索配置已损坏', 400,
        ) from exc
    if not isinstance(payload, dict):
        raise PlatformError('RETRIEVAL_PROFILE_UNSUPPORTED', '知识库检索配置已损坏', 400)
    profile = str(payload.get('profile') or '').strip().upper()
    if profile not in PROFILES:
        raise PlatformError(
            'RETRIEVAL_PROFILE_UNSUPPORTED', f'不支持的检索模式：{profile}', 400,
        )
    reranker = payload.get('reranker')
    if not isinstance(reranker, dict):
        reranker = {}
    mode = str(reranker.get('mode') or 'OFF').strip().upper()
    if mode not in RERANKER_MODES:
        raise PlatformError(
            'RETRIEVAL_PROFILE_UNSUPPORTED', f'不支持的重排序模式：{mode}', 400,
        )
    model_id = reranker.get('modelId')
    if model_id is not None and not isinstance(model_id, str):
        raise PlatformError('RETRIEVAL_PROFILE_UNSUPPORTED', '重排序模型配置不合法', 400)
    return RetrievalConfig(
        profile=profile,
        top_k=_int(payload.get('topK', default_top_k), 'topK', 1, 100),
        rrf_k=_int(payload.get('rrfK', default_rrf_k), 'rrfK', 1, 100),
        reranker_mode=mode,
        reranker_model_id=(model_id or '').strip() or None,
    )


def serialize(config: RetrievalConfig) -> str:
    return json.dumps({
        'profile': config.profile,
        'topK': config.top_k,
        'rrfK': config.rrf_k,
        'reranker': {
            'mode': config.reranker_mode,
            'modelId': config.reranker_model_id,
        },
    }, ensure_ascii=False)


def as_dto(config: RetrievalConfig) -> dict:
    return {
        'profile': config.profile,
        'topK': config.top_k,
        'rrfK': config.rrf_k,
        'reranker': {
            'mode': config.reranker_mode,
            'modelId': config.reranker_model_id,
        },
    }
