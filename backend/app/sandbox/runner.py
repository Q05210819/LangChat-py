"""Container-isolated Python runner for the sandbox.

Runs a single restricted Python script inside a hardened container: rootless non-privileged
user, read-only root filesystem, a size-bounded tmpfs workspace, all capabilities dropped, a
mandatory seccomp profile, no host directory / Docker socket / credential mounts and no
network by default. CPU/memory/PID/disk/time/output limits are enforced; the container is
killed when output exceeds the cap or the deadline passes.

There is deliberately no local-subprocess fallback: if the Docker daemon is unavailable the
caller gets ``SANDBOX_UNAVAILABLE`` (503) instead of degraded execution.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app.api.errors import PlatformError
from app.sandbox.egress import parse_egress_allowlist
from app.settings import Settings
from app.tenancy.subprocess_env import JOB_ID, ORGANIZATION_ID, tenant_env

DOCKER_BIN = 'docker'
WORKDIR = '/workspace'
_READ_CHUNK = 8192


class SandboxRuntimeError(Exception):
    """A pre-run or runtime failure that maps to a ``PlatformError`` code/status."""

    def __init__(self, code: str, message: str, http_status: int = 503) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def as_platform_error(self) -> PlatformError:
        return PlatformError(self.code, self.message, self.http_status)


@dataclass(frozen=True)
class SandboxRunResult:
    exit_code: int | None
    timed_out: bool
    output: bytes
    truncated: bool = False


class ContainerSandboxRunner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def preflight(self) -> str:
        """Validate runtime prerequisites and return the image to run.

        Raises :class:`SandboxRuntimeError` for every missing guard so the API can surface a
        clear disabled/unavailable error rather than pretend the execution succeeded.
        """
        settings = self.settings
        if not settings.sandbox_enabled:
            raise SandboxRuntimeError('SANDBOX_DISABLED', '代码执行未启用', 503)
        image = (settings.sandbox_image or '').strip()
        if not image or image not in set(settings.sandbox_allowed_images):
            raise SandboxRuntimeError('SANDBOX_IMAGE_DENIED', '沙箱镜像未在运维白名单内', 400)
        seccomp = (settings.sandbox_seccomp_profile or '').strip()
        if not seccomp or not Path(seccomp).is_file():
            raise SandboxRuntimeError(
                'SANDBOX_SECCOMP_REQUIRED', '缺少 seccomp 配置，拒绝执行', 503,
            )
        rules = parse_egress_allowlist(settings.sandbox_egress_allowlist)
        if rules:
            # There is no enforced egress proxy in this build; a non-empty allowlist would be
            # unenforceable, so fail closed rather than silently ignore it.
            raise SandboxRuntimeError(
                'SANDBOX_EGRESS_NOT_ENFORCEABLE',
                '当前部署缺少 egress 强制代理，拒绝带出网的执行', 503,
            )
        if not await self._docker_available():
            raise SandboxRuntimeError('SANDBOX_UNAVAILABLE', 'Docker 运行时不可用', 503)
        return image

    async def _docker_available(self) -> bool:
        if shutil.which(DOCKER_BIN) is None:
            return False
        try:
            process = await asyncio.create_subprocess_exec(
                DOCKER_BIN, 'version', '--format', '{{.Server.Version}}',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            return False
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except TimeoutError:
            process.kill()
            return False
        return process.returncode == 0

    def _command(self, image: str, name: str) -> list[str]:
        settings = self.settings
        seccomp = (settings.sandbox_seccomp_profile or '').strip()
        command = [
            DOCKER_BIN, 'run', '--rm', '--interactive', '--name', name,
            '--network', 'none',
            '--read-only',
            '--tmpfs', f'{WORKDIR}:rw,size={settings.sandbox_disk_limit_mb}m,nodev,nosuid',
            '--tmpfs', '/tmp:rw,size=16m,nodev,nosuid',
            '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges',
            '--security-opt', f'seccomp={seccomp}',
            '--user', '65534:65534',
            '--pids-limit', str(settings.sandbox_pids_limit),
            '--memory', settings.sandbox_memory_limit,
            '--cpus', str(settings.sandbox_cpu_limit),
        ]
        # Tenant correlation only: an untrusted script must never see the account or
        # request id, so just these two ids travel into the container environment.
        context_env = tenant_env()
        for key in (ORGANIZATION_ID, JOB_ID):
            value = context_env.get(key)
            if value:
                command.extend(['-e', f'{key}={value}'])
        command.extend(['--workdir', WORKDIR, image, 'python', '-'])
        return command

    async def run(self, *, image: str, script: str) -> SandboxRunResult:
        settings = self.settings
        name = f'langnexa-sbx-{uuid4().hex}'
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command(image, name),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except OSError as exc:
            raise SandboxRuntimeError('SANDBOX_UNAVAILABLE', '无法启动容器', 503) from exc
        try:
            output, truncated = await asyncio.wait_for(
                self._pump(process, script.encode(), name),
                timeout=settings.sandbox_timeout_seconds,
            )
        except TimeoutError:
            await self._kill(name, process)
            return SandboxRunResult(exit_code=None, timed_out=True, output=b'')
        return SandboxRunResult(
            exit_code=process.returncode, timed_out=False,
            output=output, truncated=truncated,
        )

    async def _pump(self, process, script: bytes, name: str) -> tuple[bytes, bool]:
        limit = self.settings.sandbox_output_limit_bytes
        assert process.stdin is not None and process.stdout is not None
        try:
            process.stdin.write(script)
            await process.stdin.drain()
        finally:
            if not process.stdin.is_closing():
                process.stdin.close()
        buffer = bytearray()
        truncated = False
        while True:
            chunk = await process.stdout.read(_READ_CHUNK)
            if not chunk:
                break
            if len(buffer) + len(chunk) > limit:
                buffer.extend(chunk[: max(0, limit - len(buffer))])
                truncated = True
                await self._kill(name, process)
                break
            buffer.extend(chunk)
        await process.wait()
        return bytes(buffer), truncated

    async def _kill(self, name: str, process) -> None:
        if process.returncode is None:
            try:
                killer = await asyncio.create_subprocess_exec(
                    DOCKER_BIN, 'kill', name,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=10)
            except (OSError, TimeoutError):
                pass
            process.kill()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                pass
