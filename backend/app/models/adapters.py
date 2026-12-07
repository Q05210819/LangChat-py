"""Provider adapters with explicit per-provider protocols and capabilities.

Each provider gets its own endpoint and capability declaration: a provider that has no
embedding API rejects embedding calls before any request, and an unknown provider fails
closed instead of being mapped onto another provider's endpoint. Only OpenAI-compatible
wire protocols and Gemini's native protocol are implemented here; Azure OpenAI and
Anthropic remain explicit, unimplemented options.
"""

import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import quote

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

DEFAULT_BASE_URL = 'https://api.openai.com/v1'
PROVIDER_NOT_IMPLEMENTED_HINT = '的协议适配尚未实现，不能回退到其他供应商'


@dataclass(frozen=True)
class ProviderProfile:
    base_url: str | None
    protocol: str = 'openai'
    supports_embeddings: bool = True
    stream_usage: bool = True
    requires_api_key: bool = True


PROVIDER_PROFILES: dict[str, ProviderProfile] = {
    'OPENAI': ProviderProfile(base_url=DEFAULT_BASE_URL),
    'OPENAI_COMPATIBLE': ProviderProfile(base_url=None),
    'DEEPSEEK': ProviderProfile(
        base_url='https://api.deepseek.com/v1', supports_embeddings=False,
    ),
    'DASHSCOPE': ProviderProfile(base_url='https://dashscope.aliyuncs.com/compatible-mode/v1'),
    'ZHIPU': ProviderProfile(base_url='https://open.bigmodel.cn/api/paas/v4', stream_usage=False),
    'VOLCENGINE': ProviderProfile(base_url='https://ark.cn-beijing.volces.com/api/v3'),
    'MINIMAX': ProviderProfile(
        base_url='https://api.minimax.chat/v1',
        supports_embeddings=False,
        stream_usage=False,
    ),
    'OLLAMA': ProviderProfile(
        base_url='http://localhost:11434/v1',
        stream_usage=False,
        requires_api_key=False,
    ),
    'GEMINI': ProviderProfile(
        base_url='https://generativelanguage.googleapis.com',
        protocol='gemini',
        stream_usage=False,
    ),
}

SUPPORTED_PROVIDERS = frozenset(PROVIDER_PROFILES)


class ModelAdapter(Protocol):
    provider: str

    def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]: ...

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch: ...


def create_adapter(config: ModelConfig, client: httpx.AsyncClient) -> ModelAdapter:
    provider = config.provider.strip().upper()
    profile = PROVIDER_PROFILES.get(provider)
    if profile is None:
        raise PlatformError(
            'MODEL_PROVIDER_UNSUPPORTED',
            f'供应商 {provider}{PROVIDER_NOT_IMPLEMENTED_HINT}',
            400,
        )
    if profile.protocol == 'gemini':
        return GeminiAdapter(config, client, profile)
    return OpenAICompatibleAdapter(config, client, profile)


def _int_or_none(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _timeout_error(exc: Exception) -> PlatformError:
    return PlatformError('MODEL_TIMEOUT', '模型请求超时', 504)


def _transport_error(exc: Exception) -> PlatformError:
    return PlatformError('MODEL_UPSTREAM_UNAVAILABLE', '模型上游连接失败', 502)


class _BaseAdapter:
    profile: ProviderProfile

    def __init__(
        self, config: ModelConfig, client: httpx.AsyncClient, profile: ProviderProfile,
    ):
        self.config = config
        self.client = client
        self.profile = profile
        self.provider = config.provider.strip().upper()

    def _base_url(self) -> str:
        explicit = (self.config.base_url or '').strip().rstrip('/')
        if explicit:
            return explicit
        if self.profile.base_url is None:
            raise PlatformError(
                'MODEL_CONFIG_INVALID',
                f'供应商 {self.provider} 必须显式配置 base_url，不能回退到 OpenAI 默认地址',
                400,
            )
        return self.profile.base_url.rstrip('/')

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

    def _check_embedding_capability(self) -> None:
        if self.config.type != 'EMBEDDINGS':
            raise PlatformError(
                'MODEL_CAPABILITY_UNSUPPORTED', '当前模型未声明 embedding 能力', 400,
            )
        if not self.profile.supports_embeddings:
            raise PlatformError(
                'MODEL_CAPABILITY_UNSUPPORTED',
                f'供应商 {self.provider} 未提供 embedding 接口，请改用支持向量化的模型',
                400,
            )

    def _check_dimension(self, vectors: tuple[tuple[float, ...], ...]) -> int:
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
        return dimension


class OpenAICompatibleAdapter(_BaseAdapter):
    def _chat_url(self) -> str:
        endpoint = (self.config.endpoint or '').strip()
        if endpoint:
            if endpoint.startswith(('http://', 'https://')):
                return endpoint
            return f'{self._base_url()}/{endpoint.lstrip("/")}'
        return f'{self._base_url()}/chat/completions'

    def _embeddings_url(self) -> str:
        return f'{self._base_url()}/embeddings'

    def _headers(self, accept: str = 'text/event-stream') -> dict[str, str]:
        headers = {
            'Content-Type': 'application/json',
            'Accept': accept,
        }
        if self.config.api_key:
            headers['Authorization'] = f'Bearer {self.config.api_key}'
        elif self.profile.requires_api_key:
            raise PlatformError('MODEL_CREDENTIAL_MISSING', '模型缺少 API Key 配置', 400)
        return headers

    def _payload(self, request: ModelRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'model': self.config.model,
            'stream': True,
            'messages': [self._message(message) for message in request.messages],
        }
        if self.profile.stream_usage:
            payload['stream_options'] = {'include_usage': True}
        sampling = request.sampling
        temperature = (
            sampling.temperature if sampling.temperature is not None
            else self.config.temperature
        )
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
            raise _timeout_error(exc) from exc
        except httpx.TransportError as exc:
            raise _transport_error(exc) from exc

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        self._check_embedding_capability()
        headers = self._headers('application/json')
        try:
            response = await self.client.post(
                self._embeddings_url(),
                json={'model': self.config.model, 'input': list(texts)},
                headers=headers,
                timeout=self.config.timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise _timeout_error(exc) from exc
        except httpx.TransportError as exc:
            raise _transport_error(exc) from exc
        await self._raise_for_status(response)
        try:
            body = response.json()
            data = body.get('data') or []
            usage_body = body.get('usage')
        except (json.JSONDecodeError, AttributeError) as exc:
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量响应格式不合法', 502) from exc
        ordered = sorted(data, key=lambda item: item.get('index', 0))
        vectors = tuple(tuple(float(value) for value in item.get('embedding') or [])
                        for item in ordered)
        if len(vectors) != len(texts) or any(not vector for vector in vectors):
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量数量或内容不完整', 502)
        dimension = self._check_dimension(vectors)
        usage = None
        if isinstance(usage_body, dict):
            usage = Usage(
                prompt_tokens=_int_or_none(usage_body.get('prompt_tokens')),
                completion_tokens=_int_or_none(usage_body.get('completion_tokens')),
                total_tokens=_int_or_none(usage_body.get('total_tokens')),
            )
        return EmbeddingBatch(
            model_fingerprint=f'{self.provider}:{self.config.model}',
            dimension=dimension,
            vectors=vectors,
            usage=usage,
        )


GEMINI_FINISH_REASONS = {
    'STOP': 'stop',
    'MAX_TOKENS': 'length',
    'SAFETY': 'content_filter',
    'RECITATION': 'content_filter',
    'BLOCKLIST': 'content_filter',
    'PROHIBITED_CONTENT': 'content_filter',
    'SPII': 'content_filter',
    'LANGUAGE': 'content_filter',
    'MALFORMED_FUNCTION_CALL': 'stop',
    'OTHER': 'stop',
}
GEMINI_BLOCKED_REASONS = frozenset({
    'SAFETY', 'RECITATION', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII',
})


class GeminiAdapter(_BaseAdapter):
    """Gemini's native v1beta protocol: contents/parts, URL key, SSE usage metadata."""

    def _headers(self, accept: str = 'text/event-stream') -> dict[str, str]:
        if not self.config.api_key:
            raise PlatformError('MODEL_CREDENTIAL_MISSING', '模型缺少 API Key 配置', 400)
        return {
            'x-goog-api-key': self.config.api_key,
            'Content-Type': 'application/json',
            'Accept': accept,
        }

    def _model_path(self, action: str) -> str:
        endpoint = (self.config.endpoint or '').strip()
        if endpoint.startswith(('http://', 'https://')):
            base = endpoint
        elif endpoint:
            base = f'{self._base_url()}/{endpoint.lstrip("/")}'
        else:
            base = f'{self._base_url()}/v1beta/models/{quote(self.config.model, safe="")}'
        separator = '&' if '?' in base else '?'
        if action == 'streamGenerateContent':
            return f'{base}:{action}{separator}alt=sse'
        return f'{base}:{action}'

    def _payload(self, request: ModelRequest) -> dict[str, Any]:
        system_parts: list[str] = []
        contents: list[dict[str, Any]] = []
        tool_names: dict[str, str] = {}
        for message in request.messages:
            if message.role == 'system':
                if message.content:
                    system_parts.append(message.content)
                continue
            parts: list[dict[str, Any]] = []
            if message.role == 'tool':
                name = tool_names.get(message.tool_call_id or '')
                if not name:
                    raise PlatformError(
                        'MODEL_REQUEST_INVALID',
                        'Gemini 工具结果缺少对应的工具调用名称',
                        400,
                    )
                parts.append({'functionResponse': {
                    'name': name,
                    'response': {'content': message.content},
                }})
                contents.append({'role': 'user', 'parts': parts})
                continue
            if message.content:
                parts.append({'text': message.content})
            for call in message.tool_calls or []:
                function = call.get('function') or {}
                name = function.get('name')
                if name and call.get('id'):
                    tool_names[call['id']] = name
                parts.append({'functionCall': {
                    'name': name,
                    'args': self._tool_arguments(function.get('arguments')),
                }})
            if not parts:
                continue
            role = 'model' if message.role == 'assistant' else 'user'
            contents.append({'role': role, 'parts': parts})
        payload: dict[str, Any] = {'contents': contents}
        if system_parts:
            payload['systemInstruction'] = {'parts': [{'text': '\n'.join(system_parts)}]}
        generation: dict[str, Any] = {}
        sampling = request.sampling
        temperature = (
            sampling.temperature if sampling.temperature is not None
            else self.config.temperature
        )
        top_p = sampling.top_p if sampling.top_p is not None else self.config.top_p
        max_tokens = (
            sampling.max_output_tokens
            if sampling.max_output_tokens is not None
            else self.config.max_tokens
        )
        if temperature is not None:
            generation['temperature'] = temperature
        if top_p is not None:
            generation['topP'] = top_p
        if max_tokens is not None:
            generation['maxOutputTokens'] = max_tokens
        if generation:
            payload['generationConfig'] = generation
        if request.tools:
            payload['tools'] = [{'functionDeclarations': [{
                'name': tool.name,
                'description': tool.description,
                'parameters': tool.parameters,
            } for tool in request.tools]}]
        return payload

    @staticmethod
    def _tool_arguments(value: Any) -> dict[str, Any]:
        if value is None or value == '':
            return {}
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise PlatformError(
                'MODEL_REQUEST_INVALID', '工具调用参数不是合法 JSON', 400,
            ) from exc
        if not isinstance(parsed, dict):
            raise PlatformError('MODEL_REQUEST_INVALID', '工具调用参数必须是 JSON 对象', 400)
        return parsed

    async def stream(self, request: ModelRequest) -> AsyncIterator[ModelChunk]:
        headers = self._headers()
        payload = self._payload(request)
        try:
            async with self.client.stream(
                'POST', self._model_path('streamGenerateContent'),
                json=payload, headers=headers,
                timeout=self.config.timeout_seconds,
            ) as response:
                await self._raise_for_status(response)
                finished = False
                tool_index = 0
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
                    block_reason = (event.get('promptFeedback') or {}).get('blockReason')
                    if block_reason:
                        raise PlatformError(
                            'MODEL_CONTENT_BLOCKED',
                            f'模型拒绝了该请求（{block_reason}）',
                            502,
                        )
                    usage = event.get('usageMetadata')
                    if isinstance(usage, dict):
                        yield ModelChunk(type='USAGE', usage=Usage(
                            prompt_tokens=_int_or_none(usage.get('promptTokenCount')),
                            completion_tokens=_int_or_none(usage.get('candidatesTokenCount')),
                            total_tokens=_int_or_none(usage.get('totalTokenCount')),
                        ))
                    for candidate in event.get('candidates') or []:
                        for part in (candidate.get('content') or {}).get('parts') or []:
                            text = part.get('text')
                            if isinstance(text, str) and text:
                                yield ModelChunk(type='TEXT', text=text)
                            call = part.get('functionCall')
                            if isinstance(call, dict) and call.get('name'):
                                yield ModelChunk(type='TOOL_DELTA', tool_call=ToolCallDelta(
                                    index=tool_index,
                                    id=None,
                                    name=call.get('name'),
                                    arguments=json.dumps(
                                        call.get('args') or {}, ensure_ascii=False,
                                    ),
                                ))
                                tool_index += 1
                        reason = candidate.get('finishReason')
                        if reason:
                            if reason in GEMINI_BLOCKED_REASONS:
                                raise PlatformError(
                                    'MODEL_CONTENT_BLOCKED',
                                    f'模型输出被拦截（{reason}）',
                                    502,
                                )
                            finished = True
                            yield ModelChunk(
                                type='FINISH',
                                finish_reason=GEMINI_FINISH_REASONS.get(
                                    reason, reason.lower(),
                                ),
                            )
                if not finished:
                    raise PlatformError(
                        'MODEL_STREAM_INCOMPLETE', '模型流在完成标记前中断', 502,
                    )
        except httpx.TimeoutException as exc:
            raise _timeout_error(exc) from exc
        except httpx.TransportError as exc:
            raise _transport_error(exc) from exc

    async def embed(self, texts: Sequence[str]) -> EmbeddingBatch:
        self._check_embedding_capability()
        headers = self._headers('application/json')
        model_name = f'models/{self.config.model}'
        body = {'requests': [{
            'model': model_name,
            'content': {'parts': [{'text': text}]},
        } for text in texts]}
        try:
            response = await self.client.post(
                self._model_path('batchEmbedContents'),
                json=body, headers=headers,
                timeout=self.config.timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise _timeout_error(exc) from exc
        except httpx.TransportError as exc:
            raise _transport_error(exc) from exc
        await self._raise_for_status(response)
        try:
            data = response.json().get('embeddings') or []
        except (json.JSONDecodeError, AttributeError) as exc:
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量响应格式不合法', 502) from exc
        vectors = tuple(tuple(float(value) for value in item.get('values') or [])
                        for item in data)
        if len(vectors) != len(texts) or any(not vector for vector in vectors):
            raise PlatformError('MODEL_EMBEDDING_INVALID', '向量数量或内容不完整', 502)
        dimension = self._check_dimension(vectors)
        return EmbeddingBatch(
            model_fingerprint=f'{self.provider}:{self.config.model}',
            dimension=dimension,
            vectors=vectors,
        )
