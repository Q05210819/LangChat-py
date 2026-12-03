"""Independent media adapter protocol (WS4).

A media provider is described by a :class:`MediaAdapter` that declares exactly which
capabilities it supports (``image.generate``, ``image.recognition``, ``video.generate``,
``video.poll``). A missing capability is never papered over by another model: the caller gets
an explicit ``MEDIA_CAPABILITY_UNSUPPORTED`` error. Adapters translate provider failures into
:class:`MediaError` with a stable code and an explicit ``retryable`` flag; nothing is retried
or re-routed unless the adapter classified it as retryable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

CAP_IMAGE_GENERATE = 'image.generate'
CAP_IMAGE_RECOGNITION = 'image.recognition'
CAP_VIDEO_GENERATE = 'video.generate'
CAP_VIDEO_POLL = 'video.poll'

ALL_CAPABILITIES = frozenset({
    CAP_IMAGE_GENERATE, CAP_IMAGE_RECOGNITION, CAP_VIDEO_GENERATE, CAP_VIDEO_POLL,
})

VIDEO_TERMINAL_STATUSES = frozenset({'SUCCEEDED', 'FAILED'})
VIDEO_STATUSES = frozenset({'QUEUED', 'RUNNING', 'SUCCEEDED', 'FAILED'})


class MediaError(Exception):
    """A provider failure with a stable code, HTTP status and retryability."""

    def __init__(
        self, code: str, message: str, http_status: int = 502, *, retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retryable = retryable


@dataclass(frozen=True)
class MediaContext:
    organization_id: str
    owner_id: str
    trace_id: str | None = None


@dataclass(frozen=True)
class ImageRequest:
    model_id: str
    prompt: str
    size: str | None = None
    negative_prompt: str | None = None
    input_image_file_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImageResult:
    base64_data: str | None = None
    revised_prompt: str | None = None
    url: str | None = None
    file_id: str | None = None


@dataclass(frozen=True)
class OcrRequest:
    model_id: str
    image_bytes: bytes
    media_type: str
    prompt: str | None = None


@dataclass(frozen=True)
class OcrResult:
    text: str
    model_id: str
    usage: dict | None = None


@dataclass(frozen=True)
class VideoRequest:
    model_id: str
    prompt: str
    idempotency_key: str
    negative_prompt: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    duration_seconds: int | None = None
    input_image_file_ids: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class ProviderTaskRef:
    provider: str
    task_id: str
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class VideoPollResult:
    status: str
    progress: int = 0
    file_id: str | None = None
    url: str | None = None
    error_code: str | None = None
    retryable: bool = False


@runtime_checkable
class MediaAdapter(Protocol):
    """Capability-declaring adapter. Only declared capabilities may be invoked."""

    provider: str
    capabilities: frozenset[str]

    async def generate_image(
        self, request: ImageRequest, context: MediaContext,
    ) -> ImageResult: ...

    async def recognize_image(
        self, request: OcrRequest, context: MediaContext,
    ) -> OcrResult: ...

    async def submit_video(
        self, request: VideoRequest, context: MediaContext,
    ) -> ProviderTaskRef: ...

    async def poll_video(
        self, ref: ProviderTaskRef, context: MediaContext,
    ) -> VideoPollResult: ...
