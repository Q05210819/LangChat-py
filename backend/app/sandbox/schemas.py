"""Sandbox execution inputs and DTOs."""

from pydantic import Field

from app.api.errors import PlatformDTO


class SandboxExecuteInput(PlatformDTO):
    workspace_id: str = Field(min_length=1, max_length=50)
    language: str = Field(default='python', max_length=20)
    script: str = Field(min_length=1, max_length=256 * 1024)
    input_file_ids: list[str] = Field(default_factory=list)
    run_id: str | None = Field(default=None, max_length=50)


class SandboxExecutionDTO(PlatformDTO):
    id: str
    workspace_id: str
    run_id: str | None = None
    job_id: str | None = None
    image_profile: str
    status: str
    exit_code: int | None = None
    error_code: str | None = None
    logs_file_id: str | None = None
    logs_sha256: str | None = None
    logs_truncated: bool = False
    start_time: int | None = None
    finish_time: int | None = None
    create_time: int
    artifact_file_ids: list[str] = Field(default_factory=list)
