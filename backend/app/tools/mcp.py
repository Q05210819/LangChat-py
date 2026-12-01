"""MCP tools: per-run Streamable HTTP sessions and remote STDIO sessions.

A session is opened for exactly one run and closed when that run ends. There is no
cross-run session cache, so a rotated header, endpoint or image is always picked up by the
next run and two principals can never share one upstream session. A server that fails to
connect is skipped for that run (the agent still answers) while the failure is recorded for
diagnostics; a tool that fails is returned to the model as a failed tool message and is
never retried automatically.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

from app.api.errors import PlatformError
from app.mcp.entities import McpServer
from app.mcp.service import parse_headers
from app.models.types import ToolSpec
from app.settings import Settings
from app.tools.mcp_stdio import RemoteStdioEngine
from app.tools.registry import ToolRegistry
from app.tools.types import ToolDefinition

logger = logging.getLogger(__name__)

NETWORK_TRANSPORTS = frozenset({'HTTP', 'SSE'})
STDIO_TRANSPORTS = frozenset({'STDIO', 'DOCKER'})
_INVALID = re.compile(r'[^a-zA-Z0-9_-]+')
MAX_NAME = 64
DEFAULT_SCHEMA = {'type': 'object', 'properties': {}, 'additionalProperties': False}


def config_fingerprint(server: McpServer) -> str:
    """Stable digest of everything that could change a session's credentials or route."""
    payload = json.dumps({
        'transport': server.transport,
        'sse_url': server.sse_url,
        'headers': server.headers,
        'mcp_json': server.mcp_json,
        'docker_image': server.docker_image,
        'docker_host': server.docker_host,
        'timeout': server.timeout,
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _slug(value: str, fallback: str) -> str:
    name = _INVALID.sub('-', (value or '').strip().lower()).strip('-_')
    return (name or fallback)[:32]


def _tool_schema(tool) -> dict:
    schema = getattr(tool, 'input_schema', None)
    return schema if isinstance(schema, dict) else dict(DEFAULT_SCHEMA)


def _content_text(result) -> str:
    parts: list[str] = []
    for item in getattr(result, 'content', None) or []:
        if getattr(item, 'type', None) == 'text':
            parts.append(item.text)
        elif hasattr(item, 'model_dump'):
            parts.append(json.dumps(item.model_dump(exclude_none=True), ensure_ascii=False))
        else:
            parts.append(str(item))
    structured = getattr(result, 'structured_content', None)
    if structured is not None and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False))
    return '\n'.join(parts) or '（MCP 工具未返回内容）'


def _map_connect_error(
    exc: BaseException, server: McpServer, auth_denied: bool = False,
) -> PlatformError:
    # The SDK converts a non-2xx handshake into a generic MCPError and drops the status
    # code, so the HTTP client records 401/403 responses for us during the handshake.
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if auth_denied or status in (401, 403):
        return PlatformError('MCP_AUTH_FAILED', 'MCP 服务鉴权失败', 403)
    return PlatformError(
        'MCP_CONNECT_FAILED', f'MCP 服务连接失败：{server.name}', 502,
    )


@dataclass
class McpConnection:
    server: McpServer
    session: ClientSession
    stack: AsyncExitStack
    fingerprint: str
    tools: list = field(default_factory=list)

    async def close(self) -> None:
        try:
            await self.stack.aclose()
        except Exception:
            logger.warning('MCP session close failed: %s', self.server.id)


@dataclass
class McpRun:
    registry: ToolRegistry
    connections: list[McpConnection]
    errors: list[tuple[str, str, str]]

    async def aclose(self) -> None:
        for connection in reversed(self.connections):
            await connection.close()


class McpManager:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.stdio = RemoteStdioEngine(settings)

    async def _connect(self, server: McpServer) -> McpConnection:
        transport = (server.transport or 'HTTP').strip().upper()
        stack = AsyncExitStack()
        auth = {'denied': False}

        async def record_auth(response) -> None:
            if response.status_code in (401, 403):
                auth['denied'] = True

        try:
            if transport in NETWORK_TRANSPORTS:
                url = (server.sse_url or '').strip()
                if not url:
                    raise PlatformError('MCP_CONFIG_INVALID', 'MCP 服务未配置端点地址', 400)
                # The SDK client timeout sits above our own deadline so the deadline
                # wins the race and maps to MCP_CONNECT_TIMEOUT deterministically.
                http_client = create_mcp_http_client(
                    headers=parse_headers(server.headers) or None,
                    timeout=self.settings.mcp_connect_timeout_seconds + 5,
                )
                http_client.event_hooks['response'].append(record_auth)
                await stack.enter_async_context(http_client)
                streams = await stack.enter_async_context(
                    streamable_http_client(url, http_client=http_client),
                )
            elif transport in STDIO_TRANSPORTS:
                launch_ctx = self.stdio.launch(server)
                launch = await stack.enter_async_context(launch_ctx)
                streams = await stack.enter_async_context(stdio_client(StdioServerParameters(
                    command=launch.command, args=list(launch.args), env=launch.env,
                )))
            else:
                raise PlatformError(
                    'MCP_CONFIG_INVALID', f'不支持的 MCP 传输类型：{transport}', 400,
                )
            read_stream, write_stream = streams[0], streams[1]
            session = await stack.enter_async_context(ClientSession(
                read_stream, write_stream,
                read_timeout_seconds=self.settings.mcp_tool_timeout_seconds + 5,
            ))
            await asyncio.wait_for(
                session.initialize(), timeout=self.settings.mcp_connect_timeout_seconds,
            )
            listing = await asyncio.wait_for(
                session.list_tools(), timeout=self.settings.mcp_connect_timeout_seconds,
            )
            return McpConnection(
                server=server,
                session=session,
                stack=stack,
                fingerprint=config_fingerprint(server),
                tools=list(listing.tools),
            )
        except PlatformError:
            await stack.aclose()
            raise
        except TimeoutError as exc:
            await stack.aclose()
            raise PlatformError('MCP_CONNECT_TIMEOUT', 'MCP 服务连接超时', 504) from exc
        except Exception as exc:
            await stack.aclose()
            raise _map_connect_error(exc, server, auth['denied']) from exc

    async def list_tools(self, server: McpServer) -> list:
        """Open a short-lived session and return the raw MCP tool descriptors."""
        connection = await self._connect(server)
        try:
            return list(connection.tools)
        finally:
            await connection.close()

    def _definition(
        self, connection: McpConnection, tool, name: str,
    ) -> ToolDefinition:
        session = connection.session
        remote_name = tool.name
        timeout = self.settings.mcp_tool_timeout_seconds
        description = (getattr(tool, 'description', None) or '').strip()
        summary = f'[{connection.server.name}] {description or remote_name}'

        async def execute(arguments: dict) -> str:
            try:
                result = await asyncio.wait_for(
                    session.call_tool(
                        remote_name, arguments, read_timeout_seconds=timeout + 5,
                    ),
                    timeout=timeout,
                )
            except TimeoutError as exc:
                raise PlatformError('MCP_TOOL_TIMEOUT', 'MCP 工具调用超时', 504) from exc
            except PlatformError:
                raise
            except Exception as exc:
                raise PlatformError('MCP_TOOL_FAILED', 'MCP 工具调用失败', 502) from exc
            text = _content_text(result)
            if getattr(result, 'is_error', False):
                raise PlatformError('MCP_TOOL_FAILED', text, 502)
            return text

        return ToolDefinition(
            spec=ToolSpec(
                name=name,
                description=summary[:1000],
                parameters=_tool_schema(tool),
            ),
            executor=execute,
        )

    async def open_run(self, servers: list[McpServer]) -> McpRun:
        connections: list[McpConnection] = []
        errors: list[tuple[str, str, str]] = []
        definitions: list[ToolDefinition] = []
        used: set[str] = set()

        for server in servers:
            try:
                connection = await self._connect(server)
            except PlatformError as exc:
                errors.append((server.id, exc.code, exc.message))
                logger.warning('MCP server skipped (%s): %s', server.id, exc.code)
                continue
            except Exception:
                errors.append((server.id, 'MCP_CONNECT_FAILED', 'MCP 服务连接失败'))
                logger.exception('MCP server skipped (%s): unexpected error', server.id)
                continue
            connections.append(connection)
            slug = _slug(server.name, f'mcp-{server.id[:8]}')
            tools = connection.tools[: self.settings.mcp_max_tools_per_server]
            for tool in tools:
                base = f'{slug}__{_slug(tool.name, "tool")}'[:MAX_NAME]
                name = base
                suffix = 2
                while name in used:
                    tail = f'-{suffix}'
                    name = base[: MAX_NAME - len(tail)] + tail
                    suffix += 1
                used.add(name)
                definitions.append(self._definition(connection, tool, name))

        registry = ToolRegistry(definitions, max_result_chars=self.settings.tool_result_max_chars)
        return McpRun(registry=registry, connections=connections, errors=errors)
