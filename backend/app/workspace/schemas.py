"""Workspace and workspace-file DTOs and inputs."""

from pydantic import Field

from app.api.errors import PlatformDTO


class WorkspaceDTO(PlatformDTO):
    id: str
    conversation_id: str | None = None
    name: str
    status: str
    owner_id: str
    department_id: str | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class WorkspaceInput(PlatformDTO):
    conversation_id: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, max_length=255)


class WorkspaceFileDTO(PlatformDTO):
    """A logical file entry. Never carries the OSS object key or server path."""

    id: str
    workspace_id: str
    name: str
    path: str
    media_type: str
    size: int
    kind: str
    run_id: str | None = None
    created_by: str | None = None
    create_time: int
    url: str


class WorkspaceFileRefInput(PlatformDTO):
    """Register an existing, already-authorized OSS object as a workspace file."""

    file_id: str = Field(min_length=1, max_length=50)
    path: str | None = Field(default=None, max_length=1024)
    name: str | None = Field(default=None, max_length=255)
    kind: str | None = Field(default=None, max_length=20)
    run_id: str | None = Field(default=None, max_length=50)
