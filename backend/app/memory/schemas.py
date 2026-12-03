"""Request/response DTOs for the memory endpoints (M4 WS6)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from app.api.errors import PlatformDTO

MemoryScope = Literal['PRIVATE', 'ORG']
MemoryKind = Literal['FACT', 'PREFERENCE', 'SUMMARY']
MutableMemoryStatus = Literal['ACTIVE', 'DISABLED']


class MemoryDTO(PlatformDTO):
    id: str
    owner_id: str
    department_id: str | None = None
    scope: MemoryScope = 'PRIVATE'
    kind: MemoryKind = 'FACT'
    content: str
    source_message_id: str | None = None
    confidence: float = 0.0
    status: str = 'PENDING_CONFIRMATION'
    expires_at: int | None = None
    metadata: dict = Field(default_factory=dict)
    create_time: int
    update_time: int


class MemoryUpdateInput(PlatformDTO):
    content: str | None = Field(default=None, min_length=1, max_length=4000)
    status: MutableMemoryStatus | None = None


class MemoryConfirmInput(PlatformDTO):
    """Optional edits applied in the same transaction as the confirm."""

    content: str | None = Field(default=None, min_length=1, max_length=4000)
    kind: MemoryKind | None = None
    scope: MemoryScope | None = None


class MemorySettingDTO(PlatformDTO):
    enabled: bool = False
    extraction_enabled: bool = False
    scope: MemoryScope = 'PRIVATE'
    retention_days: int = 180
    update_time: int | None = None


class MemorySettingInput(PlatformDTO):
    enabled: bool | None = None
    extraction_enabled: bool | None = None
    scope: MemoryScope | None = None
    retention_days: int | None = Field(default=None, ge=1, le=3650)


class MemoryClearResult(PlatformDTO):
    deleted_count: int
    cleanup_job_id: str


class MemoryDeleteResult(PlatformDTO):
    deleted: bool
    cleanup_job_id: str


class MemoryListQuery(PlatformDTO):
    kind: MemoryKind | None = None
    scope: MemoryScope | None = None
    status: str | None = None