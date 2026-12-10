"""Optional remote Docker Engine transport for MCP STDIO servers.

The main API process never mounts a Docker socket. An operator-configured remote engine is
reached over TLS (or SSH); the image is pinned by an allowlist, the container runs with
fixed resource limits and ``--rm``, and arguments from ``mcpJson`` are passed as an argv
list (never through a shell). When the engine is not configured the caller receives
``MCP_STDIO_NOT_CONFIGURED`` instead of a partial launch.
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from app.api.errors import PlatformError
from app.mcp.entities import McpServer
from app.settings import Settings
from app.tenancy.subprocess_env import JOB_ID, ORGANIZATION_ID, tenant_env

DOCKER_BIN = 'docker'
MAX_ARGS = 32
MAX_ARG_LEN = 500
MAX_ENV = 32
_ALLOWED_SCHEMES = ('tcp://', 'ssh://')
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


@dataclass(frozen=True)
class StdioLaunch:
    command: str
    args: tuple[str, ...] = field(repr=False)
    env: dict[str, str] = field(repr=False)
    container_name: str


def _engine_error(message: str) -> PlatformError:
    return PlatformError('MCP_STDIO_NOT_CONFIGURED', message, 400)


def docker_env(settings: Settings) -> dict[str, str]:
    env = {'DOCKER_HOST': settings.mcp_engine_docker_host}
    if settings.mcp_engine_tls_verify:
        env['DOCKER_TLS_VERIFY'] = '1'
    if settings.mcp_engine_cert_path:
        env['DOCKER_CERT_PATH'] = settings.mcp_engine_cert_path
    # Correlation ids for tooling/forensics; the MCP container itself does not need the
    # account or request id, so only these two are propagated.
    context_env = tenant_env()
    for key in (ORGANIZATION_ID, JOB_ID):
        value = context_env.get(key)
        if value:
            env[key] = value
    return env


def ensure_configured(settings: Settings) -> None:
    """Fail closed unless a trusted remote engine and image allowlist are configured."""
    if not settings.mcp_engine_enabled:
        raise _engine_error('未配置远端 MCP STDIO 引擎')
    host = (settings.mcp_engine_docker_host or '').strip()
    if not host:
        raise _engine_error('未配置远端 Docker 端点')
    if not host.startswith(_ALLOWED_SCHEMES):
        raise _engine_error('远端 Docker 端点必须是 tcp:// 或 ssh://，不允许本机 socket')
    if not settings.mcp_engine_allowed_images:
        raise _engine_error('未配置 MCP 镜像白名单')
    if settings.mcp_engine_tls_verify and host.startswith('tcp://'):
        cert_path = (settings.mcp_engine_cert_path or '').strip()
        if not cert_path or not Path(cert_path).is_dir():
            raise _engine_error('远端 Docker mTLS 证书目录不可用')


def _stdio_config(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson 不是合法的 JSON', 400) from exc
    if not isinstance(parsed, dict):
        raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson 必须是 JSON 对象', 400)
    servers = parsed.get('mcpServers')
    if isinstance(servers, dict):
        first = next(iter(servers.values()), {})
        return first if isinstance(first, dict) else {}
    return parsed


def _validated_args(raw) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_ARGS:
        raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson args 必须是不超过 32 项的数组', 400)
    args: list[str] = []
    for value in raw:
        if not isinstance(value, str) or len(value) > MAX_ARG_LEN or _CONTROL.search(value):
            raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson args 含非法参数', 400)
        args.append(value)
    return tuple(args)


def _validated_env(raw) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_ENV:
        raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson env 必须是不超过 32 项的对象', 400)
    env: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson env 必须是字符串键值', 400)
        if _CONTROL.search(key) or _CONTROL.search(value):
            raise PlatformError('MCP_CONFIG_INVALID', 'mcpJson env 含非法字符', 400)
        env[key] = value
    return env


def container_name(server: McpServer) -> str:
    return f'langnexa-mcp-{server.id[:12]}-{uuid4().hex[:8]}'


def build_launch(settings: Settings, server: McpServer) -> StdioLaunch:
    ensure_configured(settings)
    image = (server.docker_image or '').strip()
    if not image:
        raise _engine_error('MCP 服务未配置 Docker 镜像')
    if image not in settings.mcp_engine_allowed_images:
        raise PlatformError('MCP_ENGINE_IMAGE_DENIED', 'Docker 镜像不在运维白名单内', 400)

    config = _stdio_config(server.mcp_json)
    extra_args = _validated_args(config.get('args'))
    extra_env = _validated_env(config.get('env'))
    name = container_name(server)

    args = [
        '-H', settings.mcp_engine_docker_host,
        'run', '--rm', '-i',
        '--name', name,
        '--label', 'langnexa.mcp=1',
        '--memory', settings.mcp_engine_memory_limit,
        '--cpus', str(settings.mcp_engine_cpus),
        '--pids-limit', str(settings.mcp_engine_pids_limit),
        '--security-opt', 'no-new-privileges',
    ]
    for key, value in extra_env.items():
        args.extend(['-e', f'{key}={value}'])
    args.append(image)
    args.extend(extra_args)
    return StdioLaunch(
        command=DOCKER_BIN,
        args=tuple(args),
        env=docker_env(settings),
        container_name=name,
    )


async def remove_container(settings: Settings, name: str) -> None:
    """Best-effort orphan cleanup; a failed removal never masks the original error."""
    try:
        process = await asyncio.create_subprocess_exec(
            DOCKER_BIN, '-H', settings.mcp_engine_docker_host, 'rm', '-f', name,
            env=docker_env(settings),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.wait(), timeout=5)
    except Exception:
        return


class RemoteStdioEngine:
    """Serializes remote container launches and guarantees cleanup on exit."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._semaphore = asyncio.Semaphore(settings.mcp_engine_concurrency)

    @asynccontextmanager
    async def launch(self, server: McpServer):
        launch = build_launch(self.settings, server)
        try:
            await asyncio.wait_for(
                self._semaphore.acquire(), timeout=self.settings.mcp_connect_timeout_seconds,
            )
        except TimeoutError as exc:
            raise PlatformError('MCP_ENGINE_BUSY', '远端 MCP 引擎并发已满', 429) from exc
        try:
            yield launch
        finally:
            try:
                await remove_container(self.settings, launch.container_name)
            finally:
                self._semaphore.release()
