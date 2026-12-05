"""Media generation orchestration (WS4, disabled by default).

Image generation and OCR are synchronous; video generation is a durable job that is polled to
a single terminal state. The service never fabricates output: with media disabled, no provider
selected, an unknown provider, or a missing capability it fails closed with an explicit
``MEDIA_PROVIDER_UNAVAILABLE``/``MEDIA_CAPABILITY_UNSUPPORTED`` error. Provider failures are
translated from :class:`MediaError` with a stable code. A video task is taken to a single
terminal state without auto-re-submitting (retryability is recorded on the error but never
turns a provider rejection into a fabricated success).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import time
from collections.abc import AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import UserDepartment, now_ms
from app.auth.policy import ResourceRef, authorize, register_resource
from app.auth.principal import Principal
from app.billing import metering
from app.billing.adapters import instrument_media_adapter
from app.files.entities import StoredFile
from app.files.service import FileService, UploadMetadata
from app.governance.content import ContentSafetyService
from app.jobs import leases
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.media.adapters import (
    CAP_IMAGE_GENERATE,
    CAP_IMAGE_RECOGNITION,
    CAP_VIDEO_GENERATE,
    CAP_VIDEO_POLL,
    ImageRequest,
    MediaAdapter,
    MediaContext,
    MediaError,
    OcrRequest,
    VideoRequest,
)
from app.media.entities import MediaTask
from app.media.schemas import (
    ImageGenerateDTO,
    ImageGenerateInput,
    ImageRecognitionDTO,
    ImageRecognitionInput,
    VideoGenerateInput,
    VideoTaskDTO,
)
from app.settings import Settings

MEDIA_JOB_KIND = 'media.generate'
MEDIA_TERMINAL_STATUSES = frozenset({'SUCCEEDED', 'FAILED'})
_IMAGE_MEDIA_TYPES = frozenset({'image/png', 'image/jpeg', 'image/jpg', 'image/webp', 'image/gif'})

register_resource('media_task', MediaTask)


def _iter_bytes(data: bytes) -> AsyncIterator[bytes]:
    async def generator():
        for start in range(0, len(data), 64 * 1024):
            yield data[start:start + 64 * 1024]
    return generator()


def _lease(context: JobContext) -> leases.JobLease:
    return leases.JobLease(
        job_id=context.job_id, attempt=context.attempt,
        attempt_token=context.attempt_token, worker_id=context.worker_id,
    )


class MediaService:
    def __init__(
        self, settings: Settings, database, files: FileService,
        content: ContentSafetyService | None = None,
        adapters: dict[str, MediaAdapter] | None = None,
    ):
        self.settings = settings
        self.database = database
        self.files = files
        self.content = content
        self.adapters: dict[str, MediaAdapter] = {}
        for provider, adapter in (adapters or {}).items():
            self.register_adapter(provider, adapter)

    def register_adapter(self, provider: str, adapter: MediaAdapter) -> None:
        # Wrap at the only registration point so image/OCR/video submissions are metered.
        self.adapters[provider.strip()] = instrument_media_adapter(adapter)

    # ---- guards -------------------------------------------------------------
    @staticmethod
    def _require_user(principal: Principal) -> str:
        if principal.kind != 'USER' or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限使用媒体能力', 403)
        return principal.user_id

    def _provider(self, override: str | None) -> tuple[str, MediaAdapter]:
        if not self.settings.media_enabled:
            raise PlatformError('MEDIA_PROVIDER_UNAVAILABLE', '媒体生成未启用', 503)
        provider = (override or self.settings.media_provider or '').strip()
        if not provider:
            raise PlatformError('MEDIA_PROVIDER_UNAVAILABLE', '未配置媒体供应商', 503)
        adapter = self.adapters.get(provider)
        if adapter is None:
            raise PlatformError('MEDIA_PROVIDER_UNAVAILABLE', f'媒体供应商 {provider} 不可用', 503)
        return provider, adapter

    def _model(self, override: str | None) -> str:
        model = (override or self.settings.media_model or '').strip()
        if not model:
            raise PlatformError('MEDIA_MODEL_REQUIRED', '未指定媒体模型', 400)
        return model

    @staticmethod
    def _require(adapter: MediaAdapter, *capabilities: str) -> None:
        supported = adapter.capabilities or frozenset()
        missing = [cap for cap in capabilities if cap not in supported]
        if missing:
            raise PlatformError(
                'MEDIA_CAPABILITY_UNSUPPORTED',
                f'供应商不支持能力: {", ".join(missing)}', 503,
            )

    @staticmethod
    def _context(principal: Principal) -> MediaContext:
        return MediaContext(
            organization_id=principal.organization_id,
            owner_id=principal.user_id or principal.subject_id,
        )

    async def _content_ok(self, db: AsyncSession, principal: Principal, text: str) -> None:
        if self.content is None or not text:
            return
        decision = await self.content.check(
            db, text=text, direction='MEDIA', principal=principal,
        )
        if not decision.allows_side_effect():
            raise PlatformError('MEDIA_CONTENT_BLOCKED', '内容安全检查未通过', 400)

    @staticmethod
    def _decode_b64(encoded: str) -> bytes:
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PlatformError('MEDIA_BASE64_INVALID', 'base64 解码失败', 400) from exc
        if not raw:
            raise PlatformError('MEDIA_BASE64_INVALID', '图片内容为空', 400)
        return raw

    def _decode_image(self, image: str) -> tuple[bytes, str]:
        text = (image or '').strip()
        media_type = 'image/png'
        if text.startswith('data:'):
            header, separator, payload = text.partition(',')
            if not separator or ';base64' not in header:
                raise PlatformError('MEDIA_OCR_INVALID', '非法 data URL', 400)
            media_type = header[5:].split(';', 1)[0].strip().lower() or media_type
            encoded = payload
        elif text.startswith(('http://', 'https://')):
            raise PlatformError('MEDIA_OCR_INVALID', '不接受远端 URL，请直接上传图片', 400)
        else:
            encoded = text
        if media_type not in _IMAGE_MEDIA_TYPES:
            raise PlatformError('MEDIA_MEDIA_TYPE_UNSUPPORTED', f'不支持的图片类型 {media_type}', 400)
        return self._decode_b64(encoded), media_type

    # ---- image --------------------------------------------------------------
    async def image_generate(
        self, db: AsyncSession, principal: Principal, body: ImageGenerateInput,
    ) -> ImageGenerateDTO:
        self._require_user(principal)
        _, adapter = self._provider(None)
        self._require(adapter, CAP_IMAGE_GENERATE)
        model = self._model(body.model_id)
        await self._content_ok(db, principal, body.prompt)
        request = ImageRequest(
            model_id=model, prompt=body.prompt, size=body.size,
            negative_prompt=body.negative_prompt,
        )
        try:
            with metering.bind_session(db, organization_id=principal.organization_id):
                result = await adapter.generate_image(request, self._context(principal))
        except MediaError as exc:
            raise PlatformError(exc.code, exc.message, exc.http_status) from exc
        if result.file_id:
            await self.files.load(db, principal, result.file_id, action='read')
            return ImageGenerateDTO(
                file_id=result.file_id,
                url=self.files.signed_url(result.file_id, principal.organization_id),
                revised_prompt=result.revised_prompt,
            )
        if result.base64_data:
            raw = self._decode_b64(result.base64_data)
            if len(raw) > self.settings.media_max_image_bytes:
                raise PlatformError('MEDIA_IMAGE_TOO_LARGE', '生成图片超过大小上限', 400)
            ref = await self.files.put(db, principal, _iter_bytes(raw), UploadMetadata(
                purpose='MEDIA_IMAGE', original_filename='generated.png',
                media_type='image/png',
            ))
            return ImageGenerateDTO(
                base64_data=result.base64_data,
                revised_prompt=result.revised_prompt,
                url=self.files.signed_url(ref.id, principal.organization_id), file_id=ref.id,
            )
        if result.url:
            return ImageGenerateDTO(url=result.url, revised_prompt=result.revised_prompt)
        raise PlatformError('MEDIA_PROVIDER_REJECTED', '供应商未返回可显示的图片', 502)

    async def recognize_image(
        self, db: AsyncSession, principal: Principal, body: ImageRecognitionInput,
    ) -> ImageRecognitionDTO:
        self._require_user(principal)
        _, adapter = self._provider(None)
        self._require(adapter, CAP_IMAGE_RECOGNITION)
        model = self._model(body.model_id)
        raw, media_type = self._decode_image(body.image)
        if len(raw) > self.settings.media_max_image_bytes:
            raise PlatformError('MEDIA_IMAGE_TOO_LARGE', '图片超过大小上限', 400)
        if body.prompt:
            await self._content_ok(db, principal, body.prompt)
        try:
            with metering.bind_session(db, organization_id=principal.organization_id):
                result = await adapter.recognize_image(OcrRequest(
                    model_id=model, image_bytes=raw, media_type=media_type,
                    prompt=body.prompt,
                ), self._context(principal))
        except MediaError as exc:
            raise PlatformError(exc.code, exc.message, exc.http_status) from exc
        if not (result.text and result.text.strip()):
            raise PlatformError('MEDIA_OCR_EMPTY', 'OCR 未识别到文本', 502)
        return ImageRecognitionDTO(
            text=result.text, model_id=result.model_id or model, usage=result.usage,
        )

    # ---- video --------------------------------------------------------------
    async def _department(self, db: AsyncSession, user_id: str | None) -> str | None:
        if not user_id:
            return None
        return await db.scalar(select(UserDepartment.department_id).where(
            UserDepartment.user_id == user_id,
            UserDepartment.is_primary.is_(True),
        ))

    async def submit_video(
        self, db: AsyncSession, principal: Principal, body: VideoGenerateInput,
    ) -> MediaTask:
        user_id = self._require_user(principal)
        provider, adapter = self._provider(None)
        self._require(adapter, CAP_VIDEO_GENERATE, CAP_VIDEO_POLL)
        model = self._model(body.model_id)
        duration = body.duration_seconds or self.settings.media_max_video_seconds
        if duration > self.settings.media_max_video_seconds:
            raise PlatformError(
                'MEDIA_VIDEO_DURATION_TOO_LONG',
                f'视频时长不能超过 {self.settings.media_max_video_seconds} 秒', 400,
            )
        input_ids = tuple(body.input_image_file_ids or ())
        total_bytes = 0
        for file_id in input_ids:
            stored = await self.files.load(db, principal, file_id, action='read')
            total_bytes += stored.size or 0
        if total_bytes > self.settings.media_max_video_input_bytes:
            raise PlatformError('MEDIA_VIDEO_INPUT_TOO_LARGE', '视频输入文件超过大小上限', 400)
        await self._content_ok(db, principal, body.prompt)

        idempotency_key = hashlib.sha256(json.dumps({
            'org': principal.organization_id, 'owner': user_id, 'provider': provider,
            'model': model, 'prompt': body.prompt,
            'aspectRatio': body.aspect_ratio, 'resolution': body.resolution,
            'durationSeconds': duration, 'inputs': list(input_ids),
        }, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
        snapshot = {
            'modality': 'VIDEO', 'prompt': body.prompt,
            'negativePrompt': body.negative_prompt, 'aspectRatio': body.aspect_ratio,
            'resolution': body.resolution, 'durationSeconds': duration,
            'inputImageFileIds': list(input_ids), 'idempotencyKey': idempotency_key,
        }
        task = MediaTask(
            organization_id=principal.organization_id,
            owner_id=user_id,
            department_id=await self._department(db, user_id),
            provider=provider, model=model, status='QUEUED',
            request_snapshot=json.dumps(snapshot, ensure_ascii=False),
            redacted_prompt_hash=hashlib.sha256(body.prompt.encode('utf-8')).hexdigest(),
            creator=principal.subject_id, updater=principal.subject_id,
        )
        db.add(task)
        await db.flush()
        job = Job(
            organization_id=principal.organization_id,
            kind=MEDIA_JOB_KIND, status='queued',
            payload=json.dumps({
                'taskId': task.id, 'provider': provider, 'model': model,
            }, ensure_ascii=False),
            attempt=0, max_attempts=3, available_at=now_ms(), progress=0,
            creator=principal.subject_id, updater=principal.subject_id,
        )
        db.add(job)
        await db.flush()
        task.job_id = job.id
        await db.flush()
        return task

    async def get_task(
        self, db: AsyncSession, principal: Principal, task_id: str,
    ) -> MediaTask:
        await authorize(db, principal, 'read', ResourceRef('media_task', task_id))
        row = await db.scalar(select(MediaTask).where(
            MediaTask.id == task_id,
            MediaTask.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', '媒体任务不存在', 404)
        return row

    async def task_dto(self, row: MediaTask) -> VideoTaskDTO:
        url: str | None = None
        if row.result_file_id:
            url = self.files.signed_url(row.result_file_id, row.organization_id)
        else:
            snapshot = json.loads(row.request_snapshot or '{}')
            url = snapshot.get('resultUrl')
        progress = 0 if row.status == 'QUEUED' else (
            100 if row.status in MEDIA_TERMINAL_STATUSES else 50
        )
        return VideoTaskDTO(
            id=row.id, status=row.status, progress=progress,
            provider=row.provider, model=row.model,
            result_file_id=row.result_file_id, error_code=row.error_code,
            url=url, create_time=row.create_time, finish_time=row.finished_at,
        )

    # ---- job execution ------------------------------------------------------
    async def run_video_job(self, context: JobContext) -> JobResult:
        task_id = str(context.payload.get('taskId') or '')
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None or job.status != 'running'
                or job.attempt_token != context.attempt_token
            ):
                return JobResult(status='skipped')
            task = await db.get(MediaTask, task_id)
            if task is None or task.organization_id != context.organization_id:
                await leases.fail_job(
                    db, lease=_lease(context), error='媒体任务不存在', permanent=True,
                )
                return JobResult(status='failed')
            if task.status in MEDIA_TERMINAL_STATUSES:
                await leases.complete_job(db, lease=_lease(context))
                return JobResult(status='handled')
            task.status = 'RUNNING'
            await db.flush()
            provider, model = task.provider, task.model
            organization_id, owner_id = task.organization_id, task.owner_id
            snapshot = json.loads(task.request_snapshot or '{}')

        adapter = self.adapters.get(provider)
        if adapter is None:
            await self._finish_video(
                context, task_id, status='FAILED', error_code='MEDIA_PROVIDER_UNAVAILABLE',
            )
            return JobResult(status='handled')
        media_context = MediaContext(organization_id=organization_id, owner_id=owner_id)
        request = VideoRequest(
            model_id=model,
            prompt=snapshot.get('prompt', ''),
            idempotency_key=snapshot.get('idempotencyKey', ''),
            negative_prompt=snapshot.get('negativePrompt'),
            aspect_ratio=snapshot.get('aspectRatio'),
            resolution=snapshot.get('resolution'),
            duration_seconds=snapshot.get('durationSeconds'),
            input_image_file_ids=tuple(snapshot.get('inputImageFileIds') or ()),
        )
        try:
            ref = await adapter.submit_video(request, media_context)
        except MediaError as exc:
            await self._finish_video(context, task_id, status='FAILED', error_code=exc.code)
            return JobResult(status='handled')

        deadline = time.monotonic() + self.settings.media_poll_timeout_seconds
        while time.monotonic() < deadline:
            try:
                poll = await adapter.poll_video(ref, media_context)
            except MediaError as exc:
                await self._finish_video(
                    context, task_id, status='FAILED', error_code=exc.code,
                )
                return JobResult(status='handled')
            if poll.status == 'SUCCEEDED':
                await self._finish_video(
                    context, task_id, status='SUCCEEDED',
                    result_file_id=poll.file_id, result_url=poll.url,
                )
                return JobResult(status='handled')
            if poll.status == 'FAILED':
                await self._finish_video(
                    context, task_id, status='FAILED',
                    error_code=poll.error_code or 'MEDIA_PROVIDER_REJECTED',
                )
                return JobResult(status='handled')
            await asyncio.sleep(self.settings.media_poll_interval_seconds)
        await self._finish_video(context, task_id, status='FAILED', error_code='MEDIA_TIMEOUT')
        return JobResult(status='handled')

    async def _finish_video(
        self, context: JobContext, task_id: str, *, status: str,
        error_code: str | None = None, result_file_id: str | None = None,
        result_url: str | None = None,
    ) -> None:
        lease = _lease(context)
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None or job.status != 'running'
                or job.attempt_token != context.attempt_token
            ):
                return  # Lease lost to another worker: never double-write.
            task = await db.get(MediaTask, task_id)
            if task is None:
                await leases.fail_job(db, lease=lease, error='媒体任务不存在', permanent=True)
                return
            if status == 'SUCCEEDED' and not (result_file_id or result_url):
                # A "success" without downloadable media is a provider rejection.
                status, error_code = 'FAILED', 'MEDIA_PROVIDER_REJECTED'
            if status == 'SUCCEEDED':
                if result_file_id:
                    stored = await db.get(StoredFile, result_file_id)
                    if stored is not None:
                        stored.resource_kind = 'media_task'
                        stored.resource_id = task.id
                    task.result_file_id = result_file_id
                elif result_url:
                    snapshot = json.loads(task.request_snapshot or '{}')
                    snapshot['resultUrl'] = result_url
                    task.request_snapshot = json.dumps(snapshot, ensure_ascii=False)
                task.status = 'SUCCEEDED'
                task.finished_at = now_ms()
                await db.flush()
                await leases.complete_job(db, lease)
                return
            task.status = 'FAILED'
            task.error_code = error_code
            task.finished_at = now_ms()
            await db.flush()
            await leases.fail_job(
                db, lease=lease, error=error_code or '媒体生成失败', permanent=True,
            )
