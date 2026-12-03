"""Canonical tool call/result types.

A failed tool never aborts the run: the failure is returned to the model as a tool
message so it can explain or retry. Argument validation and timeouts are enforced by
:class:`app.tools.registry.ToolRegistry` before an executor is entered.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.models.types import ToolSpec


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str = ''


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    status: str
    content: str
    truncated: bool = False

    @property
    def failed(self) -> bool:
        return self.status == 'failed'


ToolExecutor = Callable[[dict[str, Any]], Awaitable[str]]


@dataclass(frozen=True)
class ToolDefinition:
    spec: ToolSpec
    executor: ToolExecutor
    # Stable identifier of the backing resource (operation key, custom-tool id, ...).
    # Event payloads use it; it is optional so existing skill/MCP definitions keep working.
    tool_id: str | None = None
