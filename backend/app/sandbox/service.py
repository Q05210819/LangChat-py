"""Sandbox execution orchestration (WS7, disabled by default).

``execute`` refuses to run unless ``Settings.sandbox_enabled`` is true (owner decision 3),
re-validates the workspace and input files, and asks the runner to confirm every isolation
prerequisite (Docker, seccomp, allowlisted image, enforceable egress) *before* creating a
durable job. The ``sandbox.exec`` handler runs the container, writes bounded logs to a private
``aigc_oss`` object owned by the execution owner, and records a single terminal state. There
is no local-subprocess fallback.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import ResourceRef, authorize, register_resource
from app.auth.principal import Principal
from app.files.entities import StoredFile
from app.files.service import FileService, UploadMetadata
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.runtime.entities import Run
from app.sandbox.entities import SANDBOX_LANGUAGES, SandboxExecution
from app.sandbox.runner import ContainerSandboxRunner, SandboxRuntimeError
from app.sandbox.schemas import SandboxExecuteInput, SandboxExecutionDTO
from app.settings import Settings
from app.workspace.entities import WorkspaceFile
from app.workspace.service import WorkspaceService

SANDBOX_JOB_KIND = 'sandbox.exec'

register_resource('sandbox_execution', SandboxExecution)


def _iter_bytes(data: bytes) -> AsyncIterator[bytes]:
    async def generator():
        for start in range(0, len(data), 64 * 1024):
            yield data[start:start + 64 * 1024]
    return generator()


class SandboxService:
    def __init__(
        self, settings: Settings, database, files: FileService,
        workspaces: WorkspaceService, runner: ContainerSandboxRunner | None = None,
    ):
        self.settings = settings
        self.database = database
        self.files = files
        self.workspaces = workspaces
        self.runner = runner or ContainerSandboxRunner(settings)

    # ---- DTO ----------------------------------------------------------------
    async def dto(self, db: AsyncSession, row: SandboxExecution) -> SandboxExecutionDTO:
        artifact_ids: list[str] = []
        if row.run_id:
            artifact_ids = list(await db.scalars(select(WorkspaceFile.id).where(
                WorkspaceFile.workspace_id == row.workspace_id,
                WorkspaceFile.run_id == row.run_id,
                WorkspaceFile.kind == 'ARTIFACT',
            )))
        return SandboxExecutionDTO(
            id=row.id,
            workspace_id=row.workspace_id,
            run_id=row.run_id,
            job_id=row.job_id,
            image_profile=row.image_profile,
            status=row.status,
            exit_code=row.exit_code,
            error_code=row.error_code,
            logs_file_id=row.logs_file_id,
            logs_sha256=row.logs_sha256,
            logs_truncated=row.logs_truncated,
            start_time=row.start_time,
            finish_time=row.finish_time,
            create_time=row.create_time,
            artifact_file_ids=artifact_ids,
        )

    async def _department(self, db: AsyncSession, user_id: str | None) -> str | None:
        if not user_id:
            return None
        return await db.scalar(select(UserDepartment.department_id).where(
            UserDepartment.user_id == user_id,
            UserDepartment.is_primary.is_(True),
        ))

    # ---- Submit -------------------------------------------------------------
    async def execute(
        self, db: AsyncSession, principal: Principal, body: SandboxExecuteInput,
    ) -> SandboxExecution:
        if not self.settings.sandbox_enabled:
            raise PlatformError('SANDBOX_DISABLED', '代码执行未启用', 503)
        if principal.kind != 'USER' or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限执行代码', 403)
        language = (body.language or 'python').strip().lower()
        if language not in SANDBOX_LANGUAGES:
            raise PlatformError('SANDBOX_LANGUAGE_UNSUPPORTED', '仅支持受限 Python', 400)
        script = body.script or ''
        if not script.strip():
            raise PlatformError('SANDBOX_SCRIPT_EMPTY', '脚本不能为空', 400)
        if len(script.encode('utf-8')) > self.settings.sandbox_max_script_bytes:
            raise PlatformError('SANDBOX_SCRIPT_TOO_LARGE', '脚本过大', 400)

        workspace = await self.workspaces.load(
            db, principal, body.workspace_id, action='update',
        )
        if body.input_file_ids:
            found = set(await db.scalars(select(WorkspaceFile.id).where(
                WorkspaceFile.workspace_id == workspace.id,
                WorkspaceFile.id.in_(body.input_file_ids),
            )))
            if found != set(body.input_file_ids):
                raise PlatformError('SANDBOX_INPUT_NOT_FOUND', '输入文件不存在', 404)
        if body.run_id:
            run = await db.get(Run, body.run_id)
            if run is None or run.organization_id != principal.organization_id:
                raise PlatformError('COMMON_404', '运行不存在', 404)

        # Confirm every isolation guard before any durable row is created.
        try:
            image = await self.runner.preflight()
        except SandboxRuntimeError as exc:
            raise exc.as_platform_error() from exc

        limits = {
            'cpu': self.settings.sandbox_cpu_limit,
            'memory': self.settings.sandbox_memory_limit,
            'pids': self.settings.sandbox_pids_limit,
            'diskMb': self.settings.sandbox_disk_limit_mb,
            'timeoutSeconds': self.settings.sandbox_timeout_seconds,
            'outputBytes': self.settings.sandbox_output_limit_bytes,
            'network': 'none',
        }
        execution = SandboxExecution(
            organization_id=principal.organization_id,
            owner_id=principal.user_id,
            department_id=await self._department(db, principal.user_id),
            workspace_id=workspace.id,
            run_id=body.run_id,
            image_profile=image,
            status='QUEUED',
            resource_limits_json=json.dumps(limits, ensure_ascii=False),
            creator=principal.subject_id,
            updater=principal.subject_id,
            create_time=now_ms(),
        )
        db.add(execution)
        await db.flush()
        job = Job(
            organization_id=principal.organization_id,
            kind=SANDBOX_JOB_KIND,
            status='queued',
            payload=json.dumps({
                'executionId': execution.id,
                'workspaceId': workspace.id,
                'language': language,
                'script': script,
                'inputFileIds': list(body.input_file_ids),
            }, ensure_ascii=False),
            attempt=0,
            max_attempts=1,
            available_at=now_ms(),
            progress=0,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(job)
        await db.flush()
        execution.job_id = job.id
        await db.flush()
        return execution

    async def load(
        self, db: AsyncSession, principal: Principal, execution_id: str,
    ) -> SandboxExecution:
        await authorize(
            db, principal, 'read', ResourceRef('sandbox_execution', execution_id),
        )
        row = await db.scalar(select(SandboxExecution).where(
            SandboxExecution.id == execution_id,
            SandboxExecution.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '执行记录不存在', 404)
        return row

    # ---- Job execution ------------------------------------------------------
    async def run_claimed(self, context: JobContext) -> JobResult:
        execution_id = str(context.payload.get('executionId') or '')
        script = str(context.payload.get('script') or '')
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None or job.status != 'running'
                or job.attempt_token != context.attempt_token
            ):
                return JobResult(status='skipped')
            execution = await db.get(SandboxExecution, execution_id)
            if execution is None or execution.organization_id != context.organization_id:
                await leases.fail_job(db, lease=_lease(context), error='执行记录不存在',
                                      permanent=True)
                return JobResult(status='failed')
            execution.status = 'RUNNING'
            execution.start_time = now_ms()
            image = execution.image_profile
            await db.flush()

        try:
            result = await self.runner.run(image=image, script=script)
        except SandboxRuntimeError as exc:
            await self._finish(
                context, execution_id,
                status='FAILED', error_code=exc.code, exit_code=None,
                output=None, truncated=False,
            )
            return JobResult(status='handled')

        max_bytes = self.settings.sandbox_max_log_bytes
        output = result.output[:max_bytes]
        truncated = result.truncated or len(result.output) > max_bytes
        if result.timed_out:
            status, error_code = 'TIMEOUT', 'SANDBOX_TIMEOUT'
        elif result.exit_code == 0:
            status, error_code = 'SUCCEEDED', None
        else:
            status, error_code = 'FAILED', 'SANDBOX_EXIT_NONZERO'
        await self._finish(
            context, execution_id, status=status, error_code=error_code,
            exit_code=result.exit_code, output=output, truncated=truncated,
        )
        return JobResult(status='handled')

    async def _finish(
        self, context: JobContext, execution_id: str, *, status: str,
        error_code: str | None, exit_code: int | None,
        output: bytes | None, truncated: bool,
    ) -> None:
        lease = _lease(context)
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None or job.status != 'running'
                or job.attempt_token != context.attempt_token
            ):
                # Lease lost to another worker: do not double-write.
                return
            execution = await db.get(SandboxExecution, execution_id)
            if execution is None:
                await leases.fail_job(db, lease=lease, error='执行记录不存在', permanent=True)
                return
            if output is not None:
                principal = Principal(
                    kind='USER',
                    subject_id=execution.owner_id,
                    organization_id=execution.organization_id,
                    user_id=execution.owner_id,
                    permissions=frozenset(),
                )
                ref = await self.files.put(
                    db, principal, _iter_bytes(output),
                    UploadMetadata(
                        purpose='SANDBOX_LOGS',
                        original_filename='sandbox-logs.txt',
                        media_type='text/plain',
                    ),
                )
                stored = await db.get(StoredFile, ref.id)
                if stored is not None:
                    stored.resource_kind = 'sandbox_execution'
                    stored.resource_id = execution.id
                execution.logs_file_id = ref.id
                execution.logs_sha256 = hashlib.sha256(output).hexdigest()
                execution.logs_truncated = truncated
            execution.status = status
            execution.exit_code = exit_code
            execution.error_code = error_code
            execution.finish_time = now_ms()
            await db.flush()
            if status == 'SUCCEEDED':
                await leases.complete_job(db, lease)
            else:
                await leases.fail_job(
                    db, lease=lease, error=error_code or '执行失败', permanent=True,
                )


def _lease(context: JobContext) -> leases.JobLease:
    return leases.JobLease(
        job_id=context.job_id,
        attempt=context.attempt,
        attempt_token=context.attempt_token,
        worker_id=context.worker_id,
    )


class SandboxExecJobHandler:
    """Kind-registry adapter. Dispatch only happens when execution is enabled."""

    def __init__(self, service: SandboxService):
        self.service = service

    async def __call__(self, context: JobContext, database) -> JobResult:
        return await self.service.run_claimed(context)
