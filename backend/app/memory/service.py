"""Memory CRUD, settings, confirm/delete and summary bookkeeping (M4 WS6).

Access is enforced in SQL via :func:`memory_predicate`; the same predicate gates the list
endpoint and vector search, so hiding a memory from the list also removes it from retrieval.
Delete is a tombstone: the row flips to ``TOMBSTONED`` immediately (list/retrieval exclude
it) and the ``memory.cleanup`` job erases the content and vectors afterwards.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select

from app.api.errors import PlatformError
from app.auth.entities import now_ms
from app.auth.principal import Principal
from app.jobs.entities import Job
from app.knowledge.schemas import JobDTO
from app.memory.access import (
    memory_predicate,
    primary_department,
    require_memory,
)
from app.memory.cleanup import CLEANUP_JOB_KIND, enqueue_cleanup
from app.memory.embedding import enqueue_embed
from app.memory.entities import (
    MEMORY_ACTIVE,
    MEMORY_ORG,
    MEMORY_PRIVATE,
    MEMORY_PURGED,
    MEMORY_STATUSES,
    MEMORY_TOMBSTONED,
    ConversationSummary,
    Memory,
    MemoryEmbedding,
    MemorySetting,
)
from app.memory.schemas import (
    MemoryConfirmInput,
    MemoryDTO,
    MemorySettingDTO,
    MemorySettingInput,
    MemoryUpdateInput,
)
from app.settings import Settings

DAY_MS = 24 * 60 * 60 * 1000
DEFAULT_RETENTION_DAYS = 180
HIDDEN_STATUSES = (MEMORY_TOMBSTONED, MEMORY_PURGED)


@dataclass(frozen=True)
class MemoryMutation:
    memory: MemoryDTO
    embed_job_id: str | None = None


def _require_user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        # API keys never receive memory grants, including their own creator's memories.
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def _metadata(raw: str | None) -> dict:
    try:
        value = json.loads(raw or '{}')
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def memory_dto(row: Memory) -> MemoryDTO:
    return MemoryDTO(
        id=row.id,
        owner_id=row.owner_id,
        department_id=row.department_id,
        scope=row.scope if row.scope in ('PRIVATE', 'ORG') else 'PRIVATE',
        kind=row.kind if row.kind in ('FACT', 'PREFERENCE', 'SUMMARY') else 'FACT',
        content=row.content,
        source_message_id=row.source_message_id,
        confidence=row.confidence or 0.0,
        status=row.status,
        expires_at=row.expires_at,
        metadata=_metadata(row.metadata_json),
        create_time=row.create_time,
        update_time=row.update_time,
    )


def setting_dto(row: MemorySetting | None) -> MemorySettingDTO:
    if row is None:
        # Absence of a row is the privacy default: everything off.
        return MemorySettingDTO()
    return MemorySettingDTO(
        enabled=row.enabled,
        extraction_enabled=row.extraction_enabled,
        scope=row.scope if row.scope in ('PRIVATE', 'ORG') else 'PRIVATE',
        retention_days=row.retention_days or DEFAULT_RETENTION_DAYS,
        update_time=row.update_time,
    )


class MemoryService:
    def __init__(self, settings: Settings, database=None):
        self.settings = settings
        self.database = database

    @property
    def org_sharing_enabled(self) -> bool:
        return bool(self.settings.memory_org_sharing_enabled)

    async def _setting_row(self, db, principal: Principal) -> MemorySetting | None:
        user_id = _require_user(principal)
        return await db.scalar(select(MemorySetting).where(
            MemorySetting.user_id == user_id,
            MemorySetting.organization_id == principal.organization_id,
        ))

    async def get_settings(self, db, principal: Principal) -> MemorySettingDTO:
        return setting_dto(await self._setting_row(db, principal))

    async def put_settings(
        self, db, principal: Principal, body: MemorySettingInput,
    ) -> MemorySettingDTO:
        user_id = _require_user(principal)
        row = await self._setting_row(db, principal)
        if row is None:
            row = MemorySetting(
                organization_id=principal.organization_id,
                user_id=user_id,
                enabled=False,
                extraction_enabled=False,
                scope=MEMORY_PRIVATE,
                retention_days=self.settings.memory_default_retention_days,
                creator=user_id,
                updater=user_id,
            )
            db.add(row)
        if body.enabled is not None:
            row.enabled = body.enabled
        if body.extraction_enabled is not None:
            row.extraction_enabled = body.extraction_enabled
        if body.scope is not None:
            row.scope = body.scope
        if body.retention_days is not None:
            row.retention_days = body.retention_days
        row.updater = user_id
        await db.flush()
        return setting_dto(row)

    async def list_memories(
        self, db, principal: Principal, *, kind: str | None = None,
        scope: str | None = None, status: str | None = None,
    ) -> list[MemoryDTO]:
        _require_user(principal)
        query = select(Memory).where(memory_predicate(
            principal, 'read', org_sharing_enabled=self.org_sharing_enabled,
        ))
        if status:
            if status not in MEMORY_STATUSES:
                raise PlatformError('COMMON_400', '未知的记忆状态', 400)
            query = query.where(Memory.status == status)
        else:
            query = query.where(Memory.status.not_in(HIDDEN_STATUSES))
        if kind:
            query = query.where(Memory.kind == kind)
        if scope:
            query = query.where(Memory.scope == scope)
        rows = await db.scalars(query.order_by(Memory.create_time.desc(), Memory.id))
        return [memory_dto(row) for row in rows]

    async def get_memory(self, db, principal: Principal, memory_id: str) -> MemoryDTO:
        _require_user(principal)
        row = require_memory(
            principal, await db.get(Memory, memory_id), 'read',
            org_sharing_enabled=self.org_sharing_enabled,
        )
        if row.status == MEMORY_PURGED:
            raise PlatformError('MEMORY_NOT_FOUND', '记忆不存在', 404)
        return memory_dto(row)

    async def _owned(self, db, principal: Principal, memory_id: str, action: str):
        _require_user(principal)
        return require_memory(
            principal, await db.get(Memory, memory_id), action,
            org_sharing_enabled=self.org_sharing_enabled,
        )

    async def update_memory(
        self, db, principal: Principal, memory_id: str, body: MemoryUpdateInput,
    ) -> MemoryMutation:
        row = await self._owned(db, principal, memory_id, 'update')
        if row.status in HIDDEN_STATUSES:
            raise PlatformError('MEMORY_NOT_FOUND', '记忆不存在', 404)
        embed_job_id: str | None = None
        if body.content is not None:
            row.content = body.content
            await self._invalidate_embedding(db, row.id)
        if body.status is not None:
            row.status = body.status
            if body.status == MEMORY_ACTIVE:
                self._ensure_expiry(row)
                await self._invalidate_embedding(db, row.id)
        if row.status == MEMORY_ACTIVE and (
            body.content is not None or body.status == MEMORY_ACTIVE
        ):
            embed_job_id = await enqueue_embed(
                db, organization_id=row.organization_id, memory_id=row.id,
                actor=principal.user_id,
            )
        row.updater = principal.user_id
        await db.flush()
        return MemoryMutation(memory_dto(row), embed_job_id)

    async def confirm_memory(
        self, db, principal: Principal, memory_id: str, body: MemoryConfirmInput,
    ) -> MemoryMutation:
        row = await self._owned(db, principal, memory_id, 'confirm')
        if row.status in HIDDEN_STATUSES:
            raise PlatformError('MEMORY_NOT_FOUND', '记忆不存在', 404)
        if body.content is not None:
            row.content = body.content
        if body.kind is not None:
            row.kind = body.kind
        if body.scope is not None:
            row.scope = body.scope
        if row.scope == MEMORY_ORG:
            if not row.department_id:
                row.department_id = await primary_department(db, principal.user_id)
            if not row.department_id:
                raise PlatformError(
                    'MEMORY_SCOPE_INVALID', '组织共享记忆需要所属部门', 400,
                )
        row.status = MEMORY_ACTIVE
        self._ensure_expiry(row)
        row.updater = principal.user_id
        await self._invalidate_embedding(db, row.id)
        embed_job_id = await enqueue_embed(
            db, organization_id=row.organization_id, memory_id=row.id,
            actor=principal.user_id,
        )
        await db.flush()
        return MemoryMutation(memory_dto(row), embed_job_id)

    async def delete_memory(
        self, db, principal: Principal, memory_id: str,
    ) -> tuple[bool, str]:
        row = await self._owned(db, principal, memory_id, 'delete')
        if row.status != MEMORY_PURGED:
            # Tombstone first: list and retrieval stop returning it immediately.
            row.status = MEMORY_TOMBSTONED
            row.updater = principal.user_id
        job_id = await enqueue_cleanup(
            db, organization_id=row.organization_id, owner_id=principal.user_id,
            memory_ids=[row.id], actor=principal.user_id,
        )
        return True, job_id

    async def clear_memories(
        self, db, principal: Principal,
    ) -> tuple[int, str]:
        user_id = _require_user(principal)
        rows = list(await db.scalars(select(Memory).where(
            Memory.organization_id == principal.organization_id,
            Memory.owner_id == user_id,
            Memory.status != MEMORY_PURGED,
        )))
        for row in rows:
            if row.status != MEMORY_TOMBSTONED:
                row.status = MEMORY_TOMBSTONED
            row.updater = user_id
        job_id = await enqueue_cleanup(
            db, organization_id=principal.organization_id, owner_id=user_id,
            memory_ids=[row.id for row in rows], actor=user_id,
        )
        return len(rows), job_id

    async def get_cleanup_job(self, db, principal: Principal, job_id: str) -> JobDTO:
        user_id = _require_user(principal)
        job = await db.scalar(select(Job).where(
            Job.id == job_id,
            Job.organization_id == principal.organization_id,
            Job.kind == CLEANUP_JOB_KIND,
        ))
        if job is None:
            raise PlatformError('COMMON_404', '任务不存在', 404)
        payload = _metadata(job.payload)
        if str(payload.get('ownerId') or '') != user_id and job.creator != user_id:
            raise PlatformError('COMMON_404', '任务不存在', 404)
        return JobDTO(
            id=job.id,
            kind=job.kind,
            status=job.status,
            progress=job.progress or 0,
            attempt=job.attempt or 0,
            max_attempts=job.max_attempts or 1,
            error=job.error,
            create_time=job.create_time,
            update_time=job.update_time,
        )

    # -- summary -------------------------------------------------------------------

    async def upsert_summary(
        self, db, *, organization_id: str, conversation_id: str,
        source_seq_start: int, source_seq_end: int, summary: str,
        schema_version: int | None = None,
    ) -> ConversationSummary:
        """Create or replace the summary for a conversation+range.

        The original messages are never deleted: a summary is an additional context
        fragment, and replacing it only rewrites this derived row.
        """
        if source_seq_end < source_seq_start:
            raise PlatformError('COMMON_400', '摘要序列范围无效', 400)
        row = await db.scalar(select(ConversationSummary).where(
            ConversationSummary.conversation_id == conversation_id,
            ConversationSummary.source_seq_start == source_seq_start,
            ConversationSummary.source_seq_end == source_seq_end,
        ))
        version = schema_version or self.settings.memory_summary_schema_version
        if row is None:
            row = ConversationSummary(
                organization_id=organization_id,
                conversation_id=conversation_id,
                source_seq_start=source_seq_start,
                source_seq_end=source_seq_end,
            )
            db.add(row)
        row.summary = summary
        row.schema_version = version
        row.status = 'ACTIVE'
        await db.flush()
        return row

    async def latest_summary(
        self, db, conversation_id: str,
    ) -> ConversationSummary | None:
        return await db.scalar(
            select(ConversationSummary)
            .where(
                ConversationSummary.conversation_id == conversation_id,
                ConversationSummary.status == 'ACTIVE',
            )
            .order_by(
                ConversationSummary.source_seq_end.desc(),
                ConversationSummary.update_time.desc(),
            )
            .limit(1)
        )

    # -- helpers -------------------------------------------------------------------

    def _ensure_expiry(self, row: Memory) -> None:
        if row.expires_at is None:
            days = self.settings.memory_default_retention_days
            row.expires_at = now_ms() + days * DAY_MS

    async def _invalidate_embedding(self, db, memory_id: str) -> None:
        rows = list(await db.scalars(select(MemoryEmbedding).where(
            MemoryEmbedding.memory_id == memory_id,
        )))
        for row in rows:
            # Excludes the stale vector from search until re-embedding finishes.
            row.index_status = 'pending'