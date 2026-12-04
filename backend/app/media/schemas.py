"""Media request/response DTOs (WS4)."""

from typing import Any

from pydantic import Field

from app.api.errors import PlatformDTO


class ImageGenerateInput(PlatformDTO):
    model_id: str | None = Field(default=None, max_length=200)
    prompt: str = Field(min_length=1, max_length=8000)
    size: str | None = Field(default=None, max_length=32)
    negative_prompt: str | None = Field(default=None, max_length=8000)


class ImageGenerateDTO(PlatformDTO):
    base64_data: str | None = None
    revised_prompt: str | None = None
    url: str | None = None
    file_id: str | None = None


class ImageRecognitionInput(PlatformDTO):
    image: str = Field(min_length=1)
    model_id: str | None = Field(default=None, max_length=200)
    prompt: str | None = Field(default=None, max_length=8000)


class ImageRecognitionDTO(PlatformDTO):
    text: str
    model_id: str
    usage: dict[str, Any] | None = None


class VideoGenerateInput(PlatformDTO):
    model_id: str | None = Field(default=None, max_length=200)
    prompt: str = Field(min_length=1, max_length=8000)
    negative_prompt: str | None = Field(default=None, max_length=8000)
    aspect_ratio: str | None = Field(default=None, max_length=32)
    resolution: str | None = Field(default=None, max_length=32)
    duration_seconds: int | None = Field(default=None, gt=0, le=600)
    input_image_file_ids: list[str] = Field(default_factory=list)


class VideoTaskDTO(PlatformDTO):
    id: str
    status: str
    progress: int = 0
    provider: str
    model: str
    result_file_id: str | None = None
    error_code: str | None = None
    url: str | None = None
    create_time: int
    finish_time: int | None = None
