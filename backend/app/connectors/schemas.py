"""Connector, custom-tool and A2A peer DTOs.

DTOs never carry credential values: only opaque ``credentialId`` references are exposed.
"""

from typing import Any, Literal

from pydantic import Field, field_validator

from app.api.errors import PlatformDTO


class OpenApiOperationInput(PlatformDTO):
    operation_key: str = Field(min_length=1, max_length=500)
    tool_name: str | None = Field(default=None, max_length=64)
    enabled: bool | None = None
    approval_required: bool | None = None
    side_effect_class: Literal['READ', 'WRITE'] | None = None


class OpenApiConnectorInput(PlatformDTO):
    name: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=2000)
    spec: dict[str, Any]
    # Write-only convenience: encrypted immediately under ``connector:<id>`` and never
    # echoed back. ``credential_id`` may instead reference an existing credential.
    credential: str | None = Field(default=None, max_length=8192)
    credential_id: str | None = Field(default=None, max_length=50)
    timeout_seconds: int | None = Field(default=None, gt=0, le=600)
    enabled: bool | None = None
    status: str | None = Field(default=None, max_length=20)
    # Explicit rename map for the rare deterministic hash collision; keys are operationKey.
    operation_names: dict[str, str] | None = None

    @field_validator('status')
    @classmethod
    def _upper(cls, value):
        return value.strip().upper() if isinstance(value, str) else value


class OpenApiOperationUpdate(PlatformDTO):
    enabled: bool | None = None
    approval_required: bool | None = None
    side_effect_class: Literal['READ', 'WRITE'] | None = None
    tool_name: str | None = Field(default=None, min_length=1, max_length=64)


class OpenApiOperationDTO(PlatformDTO):
    id: str
    connector_id: str
    operation_key: str
    operation_id: str | None = None
    http_method: str
    path: str
    tool_name: str
    schema_hash: str
    input_schema: dict[str, Any] = {}
    enabled: bool
    side_effect_class: str
    approval_required: bool
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class OpenApiConnectorDTO(PlatformDTO):
    id: str
    name: str
    base_url: str
    spec: dict[str, Any] = {}
    spec_hash: str
    credential_id: str | None = None
    timeout_seconds: int
    enabled: bool
    status: str
    operations: list[OpenApiOperationDTO] = []
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class OperationDiff(PlatformDTO):
    added: list[OpenApiOperationDTO] = []
    removed: list[OpenApiOperationDTO] = []
    changed: list[OpenApiOperationDTO] = []
    unchanged: list[OpenApiOperationDTO] = []


class DiscoveryResult(PlatformDTO):
    connector_id: str
    spec_hash: str
    diff: OperationDiff
    operations: list[OpenApiOperationDTO] = []


class ConnectorTestResult(PlatformDTO):
    ok: bool
    status_code: int
    elapsed_ms: int
    body_preview: str | None = None


class CustomToolInput(PlatformDTO):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = None
    http_method: str = Field(default='GET', max_length=10)
    url_template: str = Field(min_length=1, max_length=2000)
    parameters: dict[str, Any] = Field(
        default_factory=lambda: {
            'type': 'object', 'properties': {}, 'additionalProperties': False,
        },
    )
    header_credential_refs: dict[str, str] = Field(default_factory=dict)
    # Write-only header values; each is encrypted under ``connector:<id>`` and replaced by
    # its opaque credential id in ``headerCredentialRefs``. Values are never returned.
    header_credentials: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int | None = Field(default=None, gt=0, le=600)
    approval_required: bool = False
    enabled: bool = True

    @field_validator('http_method')
    @classmethod
    def _method(cls, value):
        return value.strip().upper()


class CustomToolDTO(PlatformDTO):
    id: str
    name: str
    description: str | None = None
    http_method: str
    url_template: str
    parameters: dict[str, Any] = {}
    header_credential_refs: dict[str, str] = {}
    timeout_seconds: int
    approval_required: bool
    enabled: bool
    tool_name: str
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class A2APeerInput(PlatformDTO):
    name: str = Field(min_length=1, max_length=200)
    card_url: str = Field(min_length=1, max_length=2000)
    # Write-only; encrypted under ``connector:<id>`` after the peer row exists.
    credential: str | None = Field(default=None, max_length=8192)
    credential_id: str | None = Field(default=None, max_length=50)
    allowed_skills: list[str] = Field(default_factory=list)
    timeout_seconds: int | None = Field(default=None, gt=0, le=600)
    enabled: bool | None = None


class A2ASkillDTO(PlatformDTO):
    id: str
    name: str
    description: str = ''
    tags: list[str] = []


class A2APeerDTO(PlatformDTO):
    id: str
    name: str
    card_url: str
    card_hash: str
    protocol_version: str
    interface_url: str
    credential_id: str | None = None
    allowed_skills: list[str] = []
    skills: list[A2ASkillDTO] = []
    timeout_seconds: int
    enabled: bool
    status: str
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class A2ADiscoveryResult(PlatformDTO):
    peer_id: str
    card_hash: str
    protocol_version: str
    skills: list[A2ASkillDTO] = []
    allowed_skills: list[str] = []
