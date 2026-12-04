"""Unified per-call tool execution context.

Connector-backed tools re-authorize the resource inside every call using the principal
captured here; the context also carries the run/request/tool identifiers that the runtime
puts on ``tool.before`` / ``tool.executed`` events.
"""

from dataclasses import dataclass

from app.auth.principal import Principal

APPROVED = 'APPROVED'
NOT_REQUIRED = 'NOT_REQUIRED'
PENDING = 'PENDING'
DENIED = 'DENIED'


@dataclass(frozen=True)
class ToolExecutionContext:
    principal: Principal
    run_id: str = ''
    tool_id: str = ''
    request_id: str = ''
    timeout_seconds: float = 30
    approval: str = NOT_REQUIRED

    @property
    def approved(self) -> bool:
        return self.approval == APPROVED
