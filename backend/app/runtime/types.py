"""Internal runtime types. They are never serialized to clients directly; the SSE
adapter in :mod:`app.api.sse` owns the wire conversion."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from app.auth.entities import now_ms
from app.models.types import ModelMessage

TERMINAL_RUN_STATUSES = frozenset(
    {'COMPLETED', 'FAILED', 'CANCELLED', 'INTERRUPTED', 'TIMEOUT'}
)


class RunCancelled(Exception):
    """Raised inside a run when the caller cancelled it."""


@dataclass(frozen=True)
class RunInput:
    agent_id: str
    conversation_id: str | None = None
    messages: Sequence[ModelMessage] = ()
    attachments: Sequence[dict[str, Any]] = ()
    revision_id: str | None = None
    # Durable workflow child runs point at the run that spawned them. The child inherits
    # the parent's principal and budget; it can never widen either.
    parent_run_id: str | None = None
    model: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class RunEvent:
    run_id: str
    seq: int
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    schema_version: int = 1
    # Persisted events carry a stable public id and a creation timestamp. Both are filled
    # when the event is emitted; the defaults keep old constructors (tests, chat runs)
    # working without threading them through every call site.
    event_id: str = field(default_factory=lambda: uuid4().hex)
    created_at: int = field(default_factory=now_ms)


@dataclass(frozen=True)
class RunResult:
    run_id: str
    conversation_id: str | None
    message_id: str | None
    status: str
    content: str
    finish_reason: str | None
    usage: dict[str, int | None] | None = None
    model: str | None = None
    error_code: str | None = None
    error_message: str | None = None
