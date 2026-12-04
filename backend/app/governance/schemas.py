"""DTOs for the governance surface (M5 WS8)."""

from __future__ import annotations

from pydantic import Field

from app.api.errors import PlatformDTO


class ModelRouteDTO(PlatformDTO):
    id: str
    organization_id: str
    department_id: str | None = None
    scene: str
    capability: str
    primary_model_id: str
    fallback_model_ids: list[str] = []
    enabled: bool = True
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class ModelRouteInput(PlatformDTO):
    department_id: str | None = Field(default=None, max_length=50)
    scene: str | None = Field(default=None, min_length=1, max_length=100)
    capability: str | None = Field(default=None, min_length=1, max_length=50)
    primary_model_id: str | None = Field(default=None, min_length=1, max_length=50)
    fallback_model_ids: list[str] | None = None
    enabled: bool | None = None


class QuotaDTO(PlatformDTO):
    id: str
    organization_id: str
    department_id: str | None = None
    subject_type: str
    subject_id: str
    window_kind: str
    window_start: int | None = None
    token_limit: int | None = None
    cost_limit: float | None = None
    action: str
    enabled: bool = True
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class QuotaInput(PlatformDTO):
    department_id: str | None = Field(default=None, max_length=50)
    subject_type: str | None = Field(default=None, min_length=1, max_length=20)
    subject_id: str | None = Field(default=None, min_length=1, max_length=50)
    window_kind: str | None = Field(default=None, min_length=1, max_length=20)
    window_start: int | None = None
    token_limit: int | None = Field(default=None, ge=0)
    cost_limit: float | None = Field(default=None, ge=0)
    action: str | None = Field(default=None, min_length=1, max_length=20)
    enabled: bool | None = None


class QuotaUsageDTO(PlatformDTO):
    quota_id: str
    subject_type: str
    subject_id: str
    window_kind: str
    window_start: int | None = None
    window_end: int | None = None
    token_limit: int | None = None
    cost_limit: float | None = None
    used_tokens: int | None = None
    used_amount: float | None = None
    reserved_tokens: int | None = None
    reserved_amount: float | None = None
    unknown: bool = False
    action: str
    enabled: bool = True


class ContentPolicyDTO(PlatformDTO):
    id: str
    organization_id: str
    department_id: str | None = None
    name: str
    scope: str
    category: str
    action: str
    threshold: float
    calibration_id: str | None = None
    enabled: bool = True
    version: int = 1
    creator: str | None = None
    updater: str | None = None
    create_time: int
    update_time: int


class ContentPolicyInput(PlatformDTO):
    department_id: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    scope: str | None = Field(default=None, min_length=1, max_length=20)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    action: str | None = Field(default=None, min_length=1, max_length=20)
    threshold: float | None = Field(default=None, ge=0, le=1)
    calibration_id: str | None = Field(default=None, max_length=100)
    enabled: bool | None = None


class CostAlertDTO(PlatformDTO):
    id: str
    organization_id: str
    department_id: str | None = None
    name: str
    metric: str
    threshold: float
    window_kind: str
    recipient_user_ids: list[str] = []
    enabled: bool = True
    creator: str | None = None
    create_time: int


class CostAlertInput(PlatformDTO):
    department_id: str | None = Field(default=None, max_length=50)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    metric: str | None = Field(default=None, min_length=1, max_length=20)
    threshold: float | None = Field(default=None, ge=0)
    window_kind: str | None = Field(default=None, min_length=1, max_length=20)
    recipient_user_ids: list[str] | None = None
    enabled: bool | None = None


class NotificationDTO(PlatformDTO):
    id: str
    category: str
    title: str
    redacted_body: str
    resource_kind: str | None = None
    resource_id: str | None = None
    read_at: int | None = None
    create_time: int
    expires_at: int | None = None


class NotificationListDTO(PlatformDTO):
    items: list[NotificationDTO] = []
    next_cursor: str | None = None


class ContentCheckDTO(PlatformDTO):
    id: str
    run_id: str | None = None
    message_id: str | None = None
    policy_id: str | None = None
    policy_version: int | None = None
    direction: str
    category: str
    provider: str
    raw_score: float | None = None
    calibrated_score: float | None = None
    action: str
    status: str
    content_hash: str
    redacted_excerpt: str | None = None
    reviewed_by: str | None = None
    reviewed_at: int | None = None
    create_time: int


class ContentReviewDecisionInput(PlatformDTO):
    decision: str = Field(min_length=1, max_length=20)
    note: str | None = Field(default=None, max_length=2000)


class SecurityEventDTO(PlatformDTO):
    id: str
    organization_id: str
    department_id: str | None = None
    actor: str | None = None
    resource_kind: str | None = None
    resource_id: str | None = None
    action: str
    decision: str
    request_id: str | None = None
    run_id: str | None = None
    policy_version: str | None = None
    metadata: dict = {}
    create_time: int
