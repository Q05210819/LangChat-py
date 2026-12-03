"""Workflow API DTOs and the request bodies for the workflow/run endpoints.

The executable DAG itself is validated by :mod:`app.workflows.validator` on the raw JSON
document (so every error can be reported at a stable JSON path). These models therefore
carry ``definition`` as an opaque mapping instead of duplicating the schema rules.
"""

from typing import Any, Literal

from pydantic import Field, field_validator

from app.api.errors import PlatformDTO

RUN_TERMINAL_STATUSES = ('COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED', 'TIMEOUT')


class WorkflowInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    visibility: str | None = Field(default=None, max_length=20)
    status: str | None = Field(default=None, max_length=20)
    definition: dict[str, Any] | None = None

    @field_validator('visibility', 'status')
    @classmethod
    def _upper(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class WorkflowValidateInput(PlatformDTO):
    """Validate either an unsaved draft or an existing revision."""

    definition: dict[str, Any] | None = None
    revision_id: str | None = Field(default=None, max_length=50)


class WorkflowPublishInput(PlatformDTO):
    revision_id: str = Field(min_length=1, max_length=50)


class WorkflowTemplateInput(PlatformDTO):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=100)
    visibility: str | None = Field(default=None, max_length=20)
    status: str | None = Field(default=None, max_length=20)
    definition: dict[str, Any] | None = None

    @field_validator('visibility', 'status')
    @classmethod
    def _upper(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class WorkflowFromTemplateInput(PlatformDTO):
    template_revision_id: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    variables: dict[str, Any] | None = None


class WorkflowTestRunInput(PlatformDTO):
    variables: dict[str, Any] | None = None
    conversation_id: str | None = Field(default=None, max_length=50)
    stream: bool = True


class WorkflowRunResumeInput(PlatformDTO):
    """Resume either an approval wait or an interrupted run.

    Approval fields are optional because a run interrupted by a process restart is
    resumed without a human decision; the service rejects a missing decision only when
    the run is actually ``WAITING_APPROVAL``.
    """

    approval_id: str | None = Field(default=None, max_length=100)
    idempotency_key: str = Field(min_length=1, max_length=200)
    decision: Literal['APPROVE', 'REJECT'] | None = None
    values: dict[str, Any] | None = None


class WorkflowDTO(PlatformDTO):
    id: str
    name: str
    description: str | None = None
    status: str = 'DRAFT'
    visibility: str = 'PRIVATE'
    current_revision_id: str | None = None
    revision_no: int | None = None
    definition: dict[str, Any] | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class WorkflowRevisionDTO(PlatformDTO):
    id: str
    workflow_id: str
    revision_no: int
    schema_version: int = 1
    definition: dict[str, Any] | None = None
    creator: str | None = None
    create_time: int


class WorkflowTemplateDTO(PlatformDTO):
    id: str
    name: str
    category: str | None = None
    status: str = 'DRAFT'
    visibility: str = 'PRIVATE'
    current_revision_id: str | None = None
    revision_no: int | None = None
    definition: dict[str, Any] | None = None
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class WorkflowTemplateRevisionDTO(PlatformDTO):
    id: str
    template_id: str
    revision_no: int
    schema_version: int = 1
    definition: dict[str, Any] | None = None
    creator: str | None = None
    create_time: int


class WorkflowIssueDTO(PlatformDTO):
    path: str
    code: str
    message: str


class WorkflowValidationDTO(PlatformDTO):
    valid: bool
    errors: list[WorkflowIssueDTO] = []


class WorkflowRunDTO(PlatformDTO):
    id: str
    status: str
    workflow_id: str | None = None
    workflow_revision_id: str | None = None
    step: int = 0
    error_code: str | None = None
    error_message: str | None = None
    checkpoint_time: int | None = None
    create_time: int
    update_time: int


class WorkflowRunEventDTO(PlatformDTO):
    schema_version: int = 1
    run_id: str
    seq: int
    event_id: str
    created_at: int
    type: str
    data: dict[str, Any] = {}


class WorkflowEventPageDTO(PlatformDTO):
    items: list[WorkflowRunEventDTO] = []
    next_after_seq: int = 0
    has_more: bool = False
    terminal: bool = False
    status: str
