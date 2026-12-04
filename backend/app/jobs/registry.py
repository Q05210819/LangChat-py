"""Kind-keyed registry of durable job handlers.

``aigc_job.kind`` is the only routing key: the dispatcher claims a row, reads its kind and
hands the payload to the handler registered for that kind. An unknown kind is a permanent
failure (``JOB_KIND_UNSUPPORTED``) rather than a silent no-op, so a deployment that forgets
to register a handler cannot leave work queued forever.

The registry is an object owned by the application (not a module global) because tests
create several apps in one process and duplicate registration must fail per app, not leak
between them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.db import Database

JOB_KIND_UNSUPPORTED = 'JOB_KIND_UNSUPPORTED'


@dataclass(frozen=True)
class JobContext:
    """Everything a handler may rely on after the dispatcher won the lease."""

    job_id: str
    organization_id: str
    kind: str
    payload: dict[str, Any]
    attempt: int
    worker_id: str
    attempt_token: str
    deadline: int


@dataclass(frozen=True)
class JobResult:
    """Handler outcome. ``handled`` means the handler already recorded the final state."""

    status: str = 'succeeded'
    progress: int = 100
    detail: dict[str, Any] = field(default_factory=dict)


class JobHandler(Protocol):
    async def __call__(self, context: JobContext, database: Database) -> JobResult: ...


class JobRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, JobHandler] = {}

    def register(self, kind: str, handler: JobHandler) -> None:
        if not kind or not kind.strip():
            raise ValueError('job kind 不能为空')
        if kind in self._handlers:
            raise ValueError(f'job kind {kind} 已注册')
        self._handlers[kind] = handler

    def get(self, kind: str) -> JobHandler | None:
        return self._handlers.get(kind)

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(sorted(self._handlers))
