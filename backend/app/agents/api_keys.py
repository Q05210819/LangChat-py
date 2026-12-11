"""Application API keys bound to one agent.

The raw key is shown exactly once, at creation. Lookup uses a SHA-256 hash; the original
value is encrypted through the shared credential store and can only be read back by the
agent owner through the dedicated secret endpoint. A key's creator and organization are
re-checked on every authentication, so disabling either blocks new requests immediately.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import AgentApiKey
from app.agents.service import AgentService
from app.api.errors import PlatformDTO, PlatformError
from app.auth.credentials import CredentialService, EncryptedSecret
from app.auth.entities import Credential, User
from app.auth.principal import Principal
from app.db import Database
from app.observability.entities import ModelCall
from app.runtime.entities import Conversation, Message, Run
from app.settings import Settings
from app.tenancy.context import tenant_bypass

KEY_PREFIX = 'sk-lc-'
STATUSES = frozenset({'ENABLED', 'DISABLED'})


def generate_key() -> str:
    return f'{KEY_PREFIX}{secrets.token_urlsafe(32)}'


def key_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def mask_key(raw: str) -> str:
    if len(raw) <= 12:
        return '****'
    return f'{raw[:10]}****{raw[-4:]}'


_RUN_GRANT = 'agent:run:'


def _trim(value: str | None, limit: int) -> str | None:
    return (value or '').strip()[:limit] or None


def bound_agent_id(principal: Principal) -> str:
    """Return the single agent a key principal may route to."""
    for grant in principal.grants:
        if grant.startswith(_RUN_GRANT):
            return grant[len(_RUN_GRANT):]
    raise PlatformError('AUTH_403', '无权限访问', 403)


def definition_grants(agent_id: str, definition: dict[str, Any]) -> frozenset[str]:
    """Grant exactly the resources resolved from one immutable revision."""
    grants = {f'{_RUN_GRANT}{agent_id}'}
    for knowledge_id in definition.get('knowledgeIds') or []:
        grants.add(f'knowledge:use:{knowledge_id}')
        grants.add(f'knowledge:read:{knowledge_id}')
    for skill_id in definition.get('skillIds') or []:
        grants.add(f'skill:use:{skill_id}')
    return frozenset(grants)


class AgentApiKeyDTO(PlatformDTO):
    id: str
    agent_id: str
    name: str = ''
    remark: str | None = None
    api_key: str = ''
    status: str = 'ENABLED'
    call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    last_call_time: int | None = None
    creator: str | None = None
    create_time: int | None = None
    update_time: int | None = None


class AgentApiKeyInput(PlatformDTO):
    name: str | None = None
    remark: str | None = None


class AgentApiKeyUpdate(PlatformDTO):
    name: str | None = None
    remark: str | None = None
    status: str | None = None


@dataclass(frozen=True)
class KeyStats:
    call_count: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    last_call_time: int | None = None


class AgentApiKeyService:
    def __init__(self, settings: Settings, database: Database):
        self.settings = settings
        self.database = database
        self.agents = AgentService(settings)
        self.credentials = CredentialService(settings)

    async def _owned_key(
        self, db: AsyncSession, principal: Principal, key_id: str,
    ) -> AgentApiKey:
        row = await db.scalar(select(AgentApiKey).where(
            AgentApiKey.id == key_id,
            AgentApiKey.organization_id == principal.organization_id,
        ))
        if row is None:
            raise PlatformError('COMMON_404', 'API Key 不存在', 404)
        # The agent owner is the only member allowed to manage or read the secret.
        await self.agents.load_owned(db, principal, row.agent_id)
        return row

    async def create(
        self, db: AsyncSession, principal: Principal, agent_id: str,
        body: AgentApiKeyInput,
    ) -> tuple[AgentApiKey, str]:
        agent = await self.agents.load_owned(db, principal, agent_id)
        raw = generate_key()
        row = AgentApiKey(
            organization_id=principal.organization_id,
            agent_id=agent.id,
            name=_trim(body.name, 100) or '',
            remark=_trim(body.remark, 500),
            key_hash=key_hash(raw),
            key_hint=mask_key(raw),
            status='ENABLED',
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        credential = await self.credentials.save(
            db, principal, purpose=f'agent-api-key:{row.id}', value=raw,
        )
        row.credential_id = credential.id if credential else None
        await db.flush()
        return row, raw

    async def list(
        self, db: AsyncSession, principal: Principal, agent_id: str,
    ) -> list[AgentApiKeyDTO]:
        await self.agents.load_owned(db, principal, agent_id)
        rows = list(await db.scalars(select(AgentApiKey).where(
            AgentApiKey.organization_id == principal.organization_id,
            AgentApiKey.agent_id == agent_id,
        ).order_by(AgentApiKey.create_time.desc(), AgentApiKey.id)))
        stats = await self._stats(db, [row.id for row in rows])
        return [
            self.dto(row, stats.get(row.id, KeyStats())) for row in rows
        ]

    async def _stats(
        self, db: AsyncSession, key_ids: list[str],
    ) -> dict[str, KeyStats]:
        if not key_ids:
            return {}
        rows = await db.execute(
            select(
                Run.api_key_id,
                func.count(ModelCall.id),
                func.coalesce(func.sum(ModelCall.prompt_tokens), 0),
                func.coalesce(func.sum(ModelCall.completion_tokens), 0),
                func.max(ModelCall.create_time),
            ).join(ModelCall, ModelCall.run_id == Run.id).where(
                Run.api_key_id.in_(key_ids),
            ).group_by(Run.api_key_id)
        )
        return {
            key_id: KeyStats(
                call_count=int(count or 0),
                input_tokens=int(input_tokens or 0),
                output_tokens=int(output_tokens or 0),
                last_call_time=int(last_call) if last_call is not None else None,
            )
            for key_id, count, input_tokens, output_tokens, last_call in rows
        }

    def dto(self, row: AgentApiKey, stats: KeyStats = KeyStats()) -> AgentApiKeyDTO:
        return AgentApiKeyDTO(
            id=row.id,
            agent_id=row.agent_id,
            name=row.name or '',
            remark=row.remark,
            api_key=row.key_hint or '****',
            status=row.status,
            call_count=stats.call_count,
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            last_call_time=stats.last_call_time,
            creator=row.creator,
            create_time=row.create_time,
            update_time=row.update_time,
        )

    async def update(
        self, db: AsyncSession, principal: Principal, key_id: str,
        body: AgentApiKeyUpdate,
    ) -> bool:
        row = await self._owned_key(db, principal, key_id)
        if body.name is not None:
            row.name = _trim(body.name, 100) or ''
        if body.remark is not None:
            row.remark = _trim(body.remark, 500)
        if body.status is not None:
            status = body.status.strip().upper()
            if status not in STATUSES:
                raise PlatformError('COMMON_400', '密钥状态不合法', 400)
            row.status = status
        row.updater = principal.subject_id
        await db.flush()
        return True

    async def delete(
        self, db: AsyncSession, principal: Principal, key_id: str,
    ) -> bool:
        row = await self._owned_key(db, principal, key_id)
        if row.credential_id:
            credential = await db.get(Credential, row.credential_id)
            if credential is not None:
                await db.delete(credential)
        await db.delete(row)
        await db.flush()
        return True

    async def secret(
        self, db: AsyncSession, principal: Principal, key_id: str,
    ) -> str:
        row = await self._owned_key(db, principal, key_id)
        if not row.credential_id:
            raise PlatformError('COMMON_404', '密钥原文不存在', 404)
        credential = await db.get(Credential, row.credential_id)
        if credential is None or credential.organization_id != principal.organization_id:
            raise PlatformError('COMMON_404', '密钥原文不存在', 404)
        try:
            return self.credentials.decrypt(
                EncryptedSecret(credential.ciphertext, credential.key_version)
            )
        except ValueError as exc:
            raise PlatformError('API_KEY_SECRET_UNAVAILABLE', '密钥原文不可读取', 500) from exc

    async def messages(
        self, db: AsyncSession, principal: Principal, key_id: str,
    ) -> list[Message]:
        await self._owned_key(db, principal, key_id)
        rows = await db.scalars(
            select(Message).join(
                Conversation, Conversation.id == Message.conversation_id,
            ).where(
                Conversation.api_key_id == key_id,
                Conversation.organization_id == principal.organization_id,
            ).order_by(Message.seq, Message.create_time, Message.id)
        )
        return list(rows)

    async def authenticate_agent_key(self, raw_key: str) -> Principal:
        """Resolve a bearer key to its API_KEY principal, failing closed on any mismatch."""
        raw = (raw_key or '').strip()
        if not raw:
            raise PlatformError('AUTH_401', '无效的 API Key', 401)
        with tenant_bypass('agents.api_keys.authenticate: resolve a bearer key before a tenant is chosen'):
            async with self.database.sessions() as db:
                row = await db.scalar(select(AgentApiKey).where(
                    AgentApiKey.key_hash == key_hash(raw),
                ))
                if row is None or row.status != 'ENABLED':
                    raise PlatformError('AUTH_401', '无效的 API Key', 401)
                user = await db.get(User, row.creator) if row.creator else None
                if (
                    user is None
                    or user.status != 1
                    or user.organization_id != row.organization_id
                ):
                    raise PlatformError('AUTH_401', 'API Key 所属账号已停用', 401)
                key = row.id
                agent_id = row.agent_id
                organization_id = row.organization_id
                user_id = user.id
        return Principal(
            kind='API_KEY',
            subject_id=key,
            organization_id=organization_id,
            user_id=user_id,
            permissions=frozenset(),
            grants=frozenset({f'{_RUN_GRANT}{agent_id}'}),
        )
