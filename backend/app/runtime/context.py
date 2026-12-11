"""Resolved, detached execution context for one run plus context-budget helpers."""

from collections.abc import Sequence
from dataclasses import dataclass

import httpx

from app.agents.service import ResolvedAgent
from app.auth.principal import Principal
from app.mcp.entities import McpServer
from app.models.entities import Model
from app.models.types import ModelMessage, SamplingParams, ToolSpec
from app.tools.mcp import McpManager
from app.tools.registry import ToolRegistry


@dataclass(frozen=True)
class RunContext:
    run_id: str
    principal: Principal
    agent: ResolvedAgent
    conversation_id: str
    model: Model
    messages: tuple[ModelMessage, ...]
    sampling: SamplingParams
    adapter: object
    client: httpx.AsyncClient
    knowledge_ids: tuple[str, ...] = ()
    retrieval: object | None = None
    tools: ToolRegistry | None = None
    mcp_servers: tuple[McpServer, ...] = ()
    mcp_manager: McpManager | None = None

    @property
    def tool_specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self.tools.specs()) if self.tools is not None else ()


def _same(left: ModelMessage, right: ModelMessage) -> bool:
    return (left.role, left.content) == (right.role, right.content)


def merge_turns(
    history: Sequence[ModelMessage], incoming: Sequence[ModelMessage],
) -> tuple[list[ModelMessage], list[ModelMessage]]:
    """Merge a client payload with persisted history without duplicating turns.

    The builder sends the full transcript while the market chat sends only the new user
    message; both are accepted. Only messages beyond the stored history are persisted.
    """
    stored = list(history)
    fresh = list(incoming)
    if stored and len(fresh) >= len(stored) and all(
        _same(stored[index], fresh[index]) for index in range(len(stored))
    ):
        return fresh, fresh[len(stored):]
    return stored + fresh, fresh


def estimate_tokens(text: str) -> int:
    ascii_chars = sum(1 for character in text if ord(character) < 128)
    return max(1, ascii_chars // 4 + len(text) - ascii_chars)


def trim_messages(
    system: ModelMessage | None,
    messages: Sequence[ModelMessage],
    context_window: int | None,
    reserved_output: int,
) -> list[ModelMessage]:
    """Keep the newest turns that fit the model's input window."""
    if not context_window:
        return list(messages)
    budget = max(1, context_window - reserved_output)
    if system is not None:
        budget -= estimate_tokens(system.content)
    kept: list[ModelMessage] = []
    used = 0
    for message in reversed(messages):
        cost = estimate_tokens(message.content)
        if kept and used + cost > budget:
            break
        kept.append(message)
        used += cost
    return list(reversed(kept))
