"""Prompt template DTOs, variables and instantiate inputs."""

from typing import Any, Literal

from pydantic import Field, field_validator

from app.api.errors import PlatformDTO

VARIABLE_TYPES = ('STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'ENUM')


class PromptVariable(PlatformDTO):
    """One typed template variable. ``default``/``enum`` are validated by the service."""

    name: str = Field(min_length=1, max_length=64)
    type: Literal['STRING', 'INTEGER', 'NUMBER', 'BOOLEAN', 'ENUM']
    required: bool = False
    default: Any | None = None
    enum: list[str] | None = None


class PromptInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    visibility: str | None = Field(default=None, max_length=20)
    status: str | None = Field(default=None, max_length=20)
    content: str | None = None
    variables: list[PromptVariable] | None = None


class PromptTemplateDTO(PlatformDTO):
    id: str
    name: str
    category: str | None = None
    visibility: str = 'PRIVATE'
    status: str = 'DRAFT'
    current_revision_id: str | None = None
    content: str = ''
    variables: list[PromptVariable] = []
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class PromptRevisionDTO(PlatformDTO):
    id: str
    template_id: str
    revision_no: int
    schema_version: int = 1
    content: str = ''
    variables: list[PromptVariable] = []
    creator: str | None = None
    create_time: int


class PromptInstantiateInput(PlatformDTO):
    variables: dict[str, Any] | None = None
    name: str | None = Field(default=None, max_length=255)
    app_type: str | None = Field(default=None, max_length=20)
    visibility: str | None = Field(default=None, max_length=20)
    # WORKFLOW/AGENTIC apps need a published workflow revision; CHAT ignores it.
    workflow_revision_id: str | None = Field(default=None, max_length=50)

    @field_validator('app_type')
    @classmethod
    def _upper(cls, value):
        return value.strip().upper() if isinstance(value, str) else value
