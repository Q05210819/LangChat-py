"""Append-only security audit trail.

Only redacted metadata is stored: sensitive keys (raw prompt/completion/ciphertext/etc.) are
dropped before serialization so an audit query can never leak the content it describes.
Within the configured retention window the rows are immutable — there is no update/delete
API; the retention handler purges whole expired rows, never rewrites them.
"""

from __future__ import annotations

import json

from sqlalchemy import select

from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.governance.entities import SecurityEvent
from app.governance.schemas import SecurityEventDTO

_SENSITIVE_KEYS = frozenset({
    'content', 'text', 'prompt', 'completion', 'message', 'payload', 'ciphertext',
    'apikey', 'api_key', 'secret', 'secretkey', 'token', 'password',
    'authorization', 'headers', 'accesstoken', 'refreshtoken', 'credential',
    'credentials', 'cookie', 'set-cookie',
})
MAX_REDACT_DEPTH = 6
MAX_REDACT_BYTES = 16 * 1024
TRUNCATED_METADATA = '"[TRUNCATED]"'


def _redact_value(value, depth: int):
    if isinstance(value, dict):
        if depth >= MAX_REDACT_DEPTH:
            return {}
        return {
            str(key): _redact_value(item, depth + 1)
            for key, item in value.items()
            if str(key).lower() not in _SENSITIVE_KEYS
        }
    if isinstance(value, (list, tuple)):
        if depth >= MAX_REDACT_DEPTH:
            return []
        return [_redact_value(item, depth + 1) for item in value]
    return value


def _redact(metadata: dict | None) -> str:
    """Recursively redact sensitive metadata keys, case-insensitively.

    Sensitive keys are dropped at every level; nested objects/arrays are walked up to
    ``MAX_REDACT_DEPTH`` and anything deeper is dropped wholesale so a crafted structure
    cannot smuggle a secret past the filter. Oversized payloads are replaced by a fixed
    marker instead of being stored verbatim.
    """
    if not metadata:
        return '{}'
    clean = _redact_value(metadata, 0)
    if not isinstance(clean, dict):
        clean = {'value': clean}
    text = json.dumps(clean, ensure_ascii=False, sort_keys=True)
    if len(text.encode('utf-8')) > MAX_REDACT_BYTES:
        return TRUNCATED_METADATA
    return text


def _metadata(raw: str | None) -> dict:
    try:
        value = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def security_event_dto(row: SecurityEvent) -> SecurityEventDTO:
    return SecurityEventDTO(
        id=row.id,
        organization_id=row.organization_id,
        department_id=row.department_id,
        actor=row.actor,
        resource_kind=row.resource_kind,
        resource_id=row.resource_id,
        action=row.action,
        decision=row.decision,
        request_id=row.request_id,
        run_id=row.run_id,
        policy_version=row.policy_version,
        metadata=_metadata(row.metadata_json),
        create_time=row.create_time,
    )


class SecurityEventService:
    def __init__(self, settings=None, database=None):
        self.settings = settings
        self.database = database

    async def append(
        self,
        db,
        *,
        organization_id: str,
        action: str,
        decision: str,
        department_id: str | None = None,
        actor: str | None = None,
        resource_kind: str | None = None,
        resource_id: str | None = None,
        request_id: str | None = None,
        run_id: str | None = None,
        policy_version: str | None = None,
        metadata: dict | None = None,
    ) -> SecurityEvent:
        row = SecurityEvent(
            organization_id=organization_id,
            department_id=department_id,
            actor=actor,
            resource_kind=resource_kind,
            resource_id=resource_id,
            action=action,
            decision=decision,
            request_id=request_id,
            run_id=run_id,
            policy_version=policy_version,
            metadata_json=_redact(metadata),
            create_time=now_ms(),
        )
        db.add(row)
        await db.flush()
        return row

    async def list_events(
        self,
        db,
        principal: Principal,
        *,
        request_id: str | None = None,
        run_id: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[SecurityEventDTO]:
        query = select(SecurityEvent).where(
            SecurityEvent.organization_id == principal.organization_id,
        )
        if request_id:
            query = query.where(SecurityEvent.request_id == request_id)
        if run_id:
            query = query.where(SecurityEvent.run_id == run_id)
        if action:
            query = query.where(SecurityEvent.action == action)
        rows = await db.scalars(
            query.order_by(SecurityEvent.create_time.desc(), SecurityEvent.id).limit(limit)
        )
        return [security_event_dto(row) for row in rows]
