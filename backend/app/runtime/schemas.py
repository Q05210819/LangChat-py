"""HTTP payloads for chat completions. Field names are camelCase on the wire."""

from typing import Any

from pydantic import Field

from app.api.errors import PlatformDTO


class ChatMessageInput(PlatformDTO):
    role: str = 'user'
    content: str = ''


class ChatCompletionInput(PlatformDTO):
    agent_id: str
    conversation_id: str | None = None
    revision_id: str | None = None
    stream: bool = True
    messages: list[ChatMessageInput] = Field(default_factory=list)
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None


class UsageDTO(PlatformDTO):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None


class ChatResultDTO(PlatformDTO):
    conversation_id: str | None = None
    message_id: str | None = None
    content: str = ''
    finish_reason: str | None = None
    usage: UsageDTO | None = None
    model: str | None = None
