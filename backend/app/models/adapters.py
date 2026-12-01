"""Provider adapters. T4 implements one controlled OpenAI-compatible protocol.

Unsupported providers raise a capability error; they are never silently mapped to
another provider's endpoint.
"""

import json
from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

import httpx

from app.api.errors import PlatformError
from app.models.types import (
    EmbeddingBatch,
    ModelChunk,
    ModelConfig,
    ModelRequest,
    ToolCallDelta,
    Usage,
)

SUPPORTED_PROVIDERS = frozenset({'OPENAI', 'OPENAI_COMPATIBLE'})
DEFAULT_BASE_URL = 'https://api.openai.com/v1'


class ModelAdapter(Protocol):
    provider: str

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]: ...

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch: ...


def create_adapter(config: ModelConfig, client: httpx.AsyncClient) -> ModelAdapter:
    provider = config.provider.strip().upper()
    if provider not in SUPPORTED_PROVIDERS:
        raise PlatformError(
            'MODEL_PROVIDER_UNSUPPORTED',
            f'供应商 {provider} 的协议适配尚未实现，不能回退到其他供应商',
            400,
        )
    return OpenAICompatibleAdapter(config, client)


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class OpenAICompatibleAdapter:
    provider = 'OPENAI'

    def __init__(self, config: ModelConfig, client: httpx.AsyncClient):
        self.config = config
        self.client = client
        self.provider = config.provider.strip().upper()

    def _base_url(self) -> str:
        return (self.config.base_url or DEFAULT_BASE_URL).rstrip('/')

    def _chat_url(self) -> str:
        endpoint = (self.config.endpoint or '').strip()
        if endpoint:
            if endpoint.startswith(('http://', 'https://')):
                return endpoint
            return f'{self._base_url()}/{endpoint.lstrip("/")}'
        return f'{self._base_url()}/chat/completions'

    def _embeddings_url(self) -> str:
        return f'{self._base_url()}/embeddings'

    def _headers(self) -> dict[str, str]:
        if not self.config.api_key:
            raise PlatformError('MODEL_CREDENTIAL_MISSING', '模型缺少 API Key 配置', 400)
        return {
            'Authorization': f'Bearer {self.config.api_key}',
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
        }

    def _payload(self, request: ModelRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'model': self.config.model,
            'stream': True,
            'stream_options': {'include_usage': True},
            'messages': [self._message(message) for message in request.messages],
        }
        sampling = request.sampling
        temperature = sampling.temperature if sampling.temperature is not None else self.config.temperature
        top_p = sampling.top_p if sampling.top_p is not None else self.config.top_p
        max_tokens = (
            sampling.max_output_tokens
            if sampling.max_output_tokens is not None
            else self.config.max_tokens
        )
        if temperature is not None:
            payload['temperature'] = temperature
        if top_p is not None:
            payload['top_p'] = top_p
        if max_tokens is not None:
            payload['max_tokens'] = max_tokens
        if request.tools:
            payload['tools'] = [{
                'type': 'function',
                'function': {
                    'name': tool.name,
                    'description': tool.description,
                    'parameters': tool.parameters,
                },
            } for tool in request.tools]
        return payload

    @staticmethod
    def _message(message) -> dict[str, Any]:
        body: dict[str, Any] = {'role': message.role, 'content': message.content}
        if message.name:
            body['name'] = message.name
        if message.tool_call_id:
            body['tool_call_id'] = message.tool_call_id
        if message.tool_calls:
            body['tool_calls'] = list(message.tool_calls)
        return body

    async def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        # The upstream body may echo credentials; never forward it verbatim.
        await response.aread()
        if response.status_code == 429:
            raise PlatformError('MODEL_RATE_LIMITED', '模型上游限流，请稍后重试', 429)
        if response.status_code in (401, 403):
            raise PlatformError('MODEL_AUTH_FAILED', '模型上游鉴权失败', 502)
        raise PlatformError(
            'MODEL_UPSTREAM_ERROR', f'模型上游返回异常状态 {response.status_code}', 502,
        )

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]:
        headers = self._headers()
        payload = self._payload(request)
        try:
            async with self.client.stream(
                'POST', self._chat_url(), json=payload, headers=headers,
                timeout=self.config.timeout_seconds,
            ) as response:
                await self._raise_for_status(response)
                finished = False
                async for line in response.aiter_lines():
                    if not line.startswith('data:'):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == '[DONE]':
                        break
                    try:
                        event = json.loads(data)
                    except json.JSONDecodeError as exc:
                        raise PlatformError(
                            'MODEL_STREAM_INVALID', '模型流返回了无法解析的数据', 502,
                        ) from exc
                    usage = event.get('usage')
                    if isinstance(usage, dict):
                        yield ModelChunk(type='USAGE', usage=Usage(
                            prompt_tokens=_int_or_none(usage.get('prompt_tokens')),
                            completion_tokens=_int_or_none(usage.get('completion_tokens')),
                            total_tokens=_int_or_none(usage.get('total_tokens')),
                        ))
                    for choice in event.get('choices') or []:
                        delta = choice.get('delta') or {}
                        text = delta.get('content')
                        if isinstance(text, str) and text:
                            yield ModelChunk(type='TEXT', text=text)
                        for call in delta.get('tool_calls') or []:
                            function = call.get('function') or {}
                            yield ModelChunk(type='TOOL_DELTA', tool_call=ToolCallDelta(
                                index=int(call.get('index') or 0),
                                id=call.get('id'),
                                name=function.get('name'),
                                arguments=function.get('arguments'),
                            ))
                        reason = choice.get('finish_reason')
                        if reason:
                            finished = True
                            yield ModelChunk(type='FINISH', finish_reason=reason)
                if not finished:
                    raise PlatformError(
                        'MODEL_STREAM_INCOMPLETE', '模型流在完成标记前中断', 502,
                    )
        except httpx.TimeoutException as exc:
            raise PlatformError('MODEL_TIMEOUT', '模型请求超时', 504) from exc
        except httpx.TransportError as exc:
            raise PlatformError('MODEL_UPSTREAM_UNAVAILABLE', '模型上游连接失败', 502) from exc

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        if self.config.type != 'EMBEDDINGS':
            raise PlatformError(
                'MODEL_CAPABILITY_UNSUPPORTED', '当前模型未声明 embedding 能力', 400,
            )
        headers = self._headers()
        try:
            response = await self.client.post(
                self._embeddings_url(),
                json={'model': self.config.model, 'input': list(texts)},
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise PlatformError('MODEL_TIMEOUT', '模型请求超时', 504) from exc
        except httpx.TransportError as exc:
            raise PlatformError('MODEL_UPSTREAM_UNAVAILABLE', '模型上游连接失败', 502) from exc
        await self._raise_for_status(response)
        try:
            data = response.json().get('data') or []
        except (json.JSONDecodeError, AttributeError) as exc:
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量响应格式不合法', 502) from exc
        ordered = sorted(data, key=lambda item: item.get('index', 0))
        vectors = tuple(tuple(float(value) for value in item.get('embedding') or [])
                        for item in ordered)
        if len(vectors) != len(texts) or any(not vector for vector in vectors):
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量数量或内容不完整', 502)
        dimension = len(vectors[0])
        if any(len(vector) != dimension for vector in vectors):
            raise PlatformError('MODEL_DIMENSION_MISMATCH', '向量维度不一致', 502)
        expected = self.config.config_json.get('dimension')
        if isinstance(expected, int) and expected > 0 and expected != dimension:
            raise PlatformError(
                'MODEL_DIMENSION_MISMATCH',
                f'向量维度 {dimension} 与模型配置 {expected} 不一致',
                502,
            )
        return EmbeddingBatch(
            model_fingerprint=f'{self.provider}:{self.config.model}',
            dimension=dimension,
            vectors=vectors,
        )
