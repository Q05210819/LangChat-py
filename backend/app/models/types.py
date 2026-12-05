"""Canonical model request/increment types shared by every provider adapter."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

ChunkType = Literal['TEXT', 'TOOL_DELTA', 'USAGE', 'FINISH']


@dataclass(frozen=True)
class ModelMessage:
    role: str
    content: str = ''
    name: str | None = None
    tool_call_id: str | None = None
    # Assistant tool-call turns use the OpenAI wire shape:
    # ``{'id', 'type': 'function', 'function': {'name', 'arguments'}}``.
    tool_calls: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str = ''
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SamplingParams:
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class ModelRequest:
    messages: Sequence[ModelMessage]
    tools: Sequence[ToolSpec] = ()
    sampling: SamplingParams = field(default_factory=SamplingParams)


@dataclass(frozen=True)
class ToolCallDelta:
    index: int
    id: str | None = None
    name: str | None = None
    arguments: str | None = None


@dataclass(frozen=True)
class Usage:
    """Unknown counters stay ``None``; callers must not treat them as zero."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


@dataclass(frozen=True)
class ModelChunk:
    type: ChunkType
    text: str | None = None
    tool_call: ToolCallDelta | None = None
    usage: Usage | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class EmbeddingBatch:
    model_fingerprint: str
    dimension: int
    vectors: tuple[tuple[float, ...], ...]
    # Token usage when the provider reports it; ``None`` means the embedder did not
    # say, and metering must not treat that as zero.
    usage: Usage | None = None


@dataclass(frozen=True)
class ModelConfig:
    """Decrypted, adapter-facing view of a stored model configuration."""

    provider: str
    type: str
    model: str
    base_url: str | None = None
    endpoint: str | None = None
    api_key: str | None = field(default=None, repr=False)
    secret_key: str | None = field(default=None, repr=False)
    timeout_seconds: float | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    config_json: dict[str, Any] = field(default_factory=dict)
