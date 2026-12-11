"""Tool registry: schema validation, timeouts and bounded results.

Only explicitly registered tools are callable. Arguments are parsed as a JSON object and
validated against the advertised JSON Schema before the executor runs, so a model cannot
reach application code with a malformed payload.
"""

import asyncio
import json
from collections.abc import Iterable
from dataclasses import replace

import jsonschema

from app.api.errors import PlatformError
from app.models.types import ToolSpec
from app.tools.types import ToolCall, ToolDefinition, ToolResult

MAX_TOOL_NAME = 64


def unique_name(base: str, used: set[str]) -> str:
    """Return ``base`` with a numeric suffix if the name is already taken."""
    suffix = 2
    name = base
    while name in used:
        tail = f'-{suffix}'
        name = base[: MAX_TOOL_NAME - len(tail)] + tail
        suffix += 1
    return name


class ToolRegistry:
    def __init__(
        self, definitions: Iterable[ToolDefinition] = (), max_result_chars: int = 200_000,
    ):
        self.max_result_chars = max_result_chars
        self._definitions: dict[str, ToolDefinition] = {}
        for definition in definitions:
            self.register(definition)

    def register(self, definition: ToolDefinition) -> None:
        if definition.spec.name in self._definitions:
            raise ValueError(f'Tool already registered: {definition.spec.name}')
        self._definitions[definition.spec.name] = definition

    def specs(self) -> list[ToolSpec]:
        return [definition.spec for definition in self._definitions.values()]

    def definitions(self) -> list[ToolDefinition]:
        return list(self._definitions.values())

    def get(self, name: str) -> ToolDefinition | None:
        return self._definitions.get(name)

    async def execute(self, call: ToolCall, timeout_seconds: float) -> ToolResult:
        definition = self._definitions.get(call.name)
        if definition is None:
            return ToolResult(call.id, 'failed', f'未知工具：{call.name}')
        try:
            arguments = json.loads(call.arguments or '{}')
        except json.JSONDecodeError:
            return ToolResult(call.id, 'failed', '工具参数不是合法的 JSON 对象')
        if not isinstance(arguments, dict):
            return ToolResult(call.id, 'failed', '工具参数必须是 JSON 对象')
        try:
            jsonschema.validate(arguments, definition.spec.parameters)
        except jsonschema.ValidationError as exc:
            return ToolResult(call.id, 'failed', f'工具参数不合法：{exc.message}')
        try:
            content = await asyncio.wait_for(
                definition.executor(arguments), timeout=timeout_seconds,
            )
        except TimeoutError:
            return ToolResult(call.id, 'failed', '工具执行超时')
        except PlatformError as exc:
            return ToolResult(call.id, 'failed', f'工具执行失败：{exc.message}')
        except Exception:
            return ToolResult(call.id, 'failed', '工具执行失败')
        if not isinstance(content, str):
            content = str(content)
        truncated = len(content) > self.max_result_chars
        if truncated:
            content = content[: self.max_result_chars]
        return ToolResult(call.id, 'completed', content, truncated=truncated)


def merge_registries(
    *registries: ToolRegistry | None, max_result_chars: int = 200_000,
) -> ToolRegistry:
    """Combine skill and MCP tools; later collisions get a numeric suffix."""
    merged = ToolRegistry(max_result_chars=max_result_chars)
    used: set[str] = set()
    for registry in registries:
        if registry is None:
            continue
        for definition in registry.definitions():
            name = definition.spec.name
            if merged.get(name) is not None:
                name = unique_name(name, used)
                definition = replace(
                    definition, spec=replace(definition.spec, name=name),
                )
            merged.register(definition)
            used.add(name)
    return merged
