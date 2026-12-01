"""Conversation and message persistence plus replay of stored run events.

Conversations are private to their creator. A missing or foreign conversation is always
reported as ``CONVERSATION_NOT_FOUND`` so ids cannot be probed across users.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.service import AgentService
from app.api.errors import PlatformDTO, PlatformError
from app.auth.principal import Principal
from app.runtime.entities import Conversation, Message, Run, RunEventRow
from app.settings import Settings


class ConversationDTO(PlatformDTO):
    id: str
    agent_id: str
    title: str
    share_id: str | None = None
    creator: str | None = None
    create_time: int
    update_time: int


class ConversationInput(PlatformDTO):
    agent_id: str
    title: str | None = None
    share_id: str | None = None


class ConversationUpdate(PlatformDTO):
    title: str


class MessageDTO(PlatformDTO):
    id: str
    conversation_id: str | None = None
    agent_id: str | None = None
    chat_id: str | None = None
    role: str
    message: str = ''
    type: str = 'text'
    model: str | None = None
    input_token: int | None = None
    output_token: int | None = None
    duration: int | None = None
    finish_reason: str | None = None
    likes: int = 0
    trace_info: str | None = None
    attachments: str | None = None
    create_time: int


class MessageEventDTO(PlatformDTO):
    id: str
    agent_id: str | None = None
    chat_id: str | None = None
    conversation_id: str | None = None
    event_index: int
    event_name: str
    event_status: str | None = None
    event_type: str
    message_id: str | None = None
    payload_json: str
    create_time: int


def _user(principal: Principal) -> str:
    if principal.kind != 'USER' or not principal.user_id:
        raise PlatformError('AUTH_403', '无权限访问', 403)
    return principal.user_id


def conversation_dto(row: Conversation) -> ConversationDTO:
    return ConversationDTO(
        id=row.id,
        agent_id=row.agent_id,
        title=row.title,
        share_id=row.share_id,
        creator=row.creator,
        create_time=row.create_time,
        update_time=row.update_time,
    )


def message_dto(row: Message) -> MessageDTO:
    return MessageDTO(
        id=row.id,
        conversation_id=row.conversation_id,
        agent_id=row.agent_id,
        chat_id=row.chat_id,
        role=row.role,
        message=row.message or '',
        type=row.type or 'text',
        model=row.model,
        input_token=row.input_token,
        output_token=row.output_token,
        duration=row.duration,
        finish_reason=row.finish_reason,
        likes=row.likes or 0,
        trace_info=row.trace_info,
        attachments=row.attachments,
        create_time=row.create_time,
    )


def event_dto(row: RunEventRow) -> MessageEventDTO:
    return MessageEventDTO(
        id=row.id,
        agent_id=row.agent_id,
        chat_id=row.chat_id,
        conversation_id=row.conversation_id,
        event_index=row.seq,
        event_name=row.type,
        event_status='completed',
        event_type=row.type,
        message_id=row.message_id,
        payload_json=row.payload,
        create_time=row.create_time,
    )


class ConversationService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.agents = AgentService(settings)

    async def load_owned(
        self, db: AsyncSession, principal: Principal, conversation_id: str,
    ) -> Conversation:
        user_id = _user(principal)
        row = await db.scalar(select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.organization_id == principal.organization_id,
            Conversation.api_key_id.is_(None),
        ))
        if row is None or row.owner_id != user_id:
            raise PlatformError('CONVERSATION_NOT_FOUND', '会话不存在', 404)
        return row

    async def create(
        self, db: AsyncSession, principal: Principal, body: ConversationInput,
    ) -> Conversation:
        user_id = _user(principal)
        agent = await self.agents.load_visible(db, principal, body.agent_id)
        title = (body.title or '').strip() or '新会话'
        row = Conversation(
            organization_id=principal.organization_id,
            owner_id=user_id,
            agent_id=agent.id,
            title=title[:255],
            share_id=body.share_id,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return row

    async def list(
        self, db: AsyncSession, principal: Principal, agent_id: str | None = None,
    ) -> list[Conversation]:
        user_id = _user(principal)
        query = select(Conversation).where(
            Conversation.organization_id == principal.organization_id,
            Conversation.owner_id == user_id,
            Conversation.api_key_id.is_(None),
        )
        if agent_id:
            query = query.where(Conversation.agent_id == agent_id)
        rows = await db.scalars(query.order_by(
            Conversation.update_time.desc(), Conversation.id,
        ))
        return list(rows)

    async def rename(
        self, db: AsyncSession, principal: Principal, conversation_id: str, title: str,
    ) -> bool:
        row = await self.load_owned(db, principal, conversation_id)
        cleaned = (title or '').strip()
        if not cleaned:
            raise PlatformError('COMMON_400', 'title 不能为空', 400)
        row.title = cleaned[:255]
        row.updater = principal.subject_id
        await db.flush()
        return True

    async def delete(
        self, db: AsyncSession, principal: Principal, conversation_id: str,
    ) -> bool:
        row = await self.load_owned(db, principal, conversation_id)
        await db.execute(delete(Message).where(Message.conversation_id == row.id))
        await db.execute(delete(Run).where(Run.conversation_id == row.id))
        await db.delete(row)
        await db.flush()
        return True

    async def messages(
        self, db: AsyncSession, principal: Principal, conversation_id: str,
    ) -> list[Message]:
        await self.load_owned(db, principal, conversation_id)
        rows = await db.scalars(select(Message).where(
            Message.conversation_id == conversation_id,
        ).order_by(Message.seq, Message.create_time, Message.id))
        return list(rows)

    async def last_seq(self, db: AsyncSession, conversation_id: str | None) -> int:
        if not conversation_id:
            return 0
        return await db.scalar(select(func.max(Message.seq)).where(
            Message.conversation_id == conversation_id,
        )) or 0

    async def events(
        self,
        db: AsyncSession,
        principal: Principal,
        *,
        chat_id: str | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        event_name: str | None = None,
    ) -> list[RunEventRow]:
        query = select(RunEventRow).where(
            RunEventRow.organization_id == principal.organization_id,
            RunEventRow.principal_id == _user(principal),
        )
        if chat_id:
            query = query.where(RunEventRow.chat_id == chat_id)
        if conversation_id:
            query = query.where(RunEventRow.conversation_id == conversation_id)
        if message_id:
            query = query.where(RunEventRow.message_id == message_id)
        if event_name:
            query = query.where(RunEventRow.type == event_name)
        rows = await db.scalars(query.order_by(
            RunEventRow.create_time, RunEventRow.seq,
        ).limit(1000))
        return list(rows)

    async def ensure_for_run(
        self,
        db: AsyncSession,
        principal: Principal,
        agent_id: str,
        conversation_id: str | None,
        first_message: str,
    ) -> Conversation:
        """Resolve the run's conversation, creating it with the caller-provided id.

        A conversation opened through an API key belongs to that key: a user (even the key
        creator) cannot read or resume it, and a key cannot touch user conversations.
        """
        if principal.kind == 'API_KEY' and principal.user_id:
            owner_id = principal.user_id
            api_key_id: str | None = principal.subject_id
            default_title = (first_message or '').strip()[:50] or 'API Key 会话'
        else:
            owner_id = _user(principal)
            api_key_id = None
            default_title = 'Agent 构建调试'

        if conversation_id:
            existing = await db.get(Conversation, conversation_id)
            if existing is not None:
                if existing.organization_id != principal.organization_id:
                    raise PlatformError('CONVERSATION_NOT_FOUND', '会话不存在', 404)
                if api_key_id is not None:
                    if existing.api_key_id != api_key_id:
                        raise PlatformError('CONVERSATION_NOT_FOUND', '会话不存在', 404)
                elif existing.api_key_id is not None or existing.owner_id != owner_id:
                    raise PlatformError('CONVERSATION_NOT_FOUND', '会话不存在', 404)
                if existing.agent_id != agent_id:
                    raise PlatformError(
                        'CONVERSATION_AGENT_MISMATCH', '会话不属于该智能体', 400,
                    )
                return existing
            row = Conversation(
                id=conversation_id,
                organization_id=principal.organization_id,
                owner_id=owner_id,
                agent_id=agent_id,
                title=default_title,
                api_key_id=api_key_id,
                creator=principal.subject_id,
                updater=principal.subject_id,
            )
            db.add(row)
            await db.flush()
            return row

        row = Conversation(
            organization_id=principal.organization_id,
            owner_id=owner_id,
            agent_id=agent_id,
            title=(first_message or '').strip()[:50] or '新会话',
            api_key_id=api_key_id,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )
        db.add(row)
        await db.flush()
        return row

    async def history(
        self, db: AsyncSession, conversation_id: str,
    ) -> list[Message]:
        rows = await db.scalars(select(Message).where(
            Message.conversation_id == conversation_id,
            Message.role.in_(('user', 'assistant')),
        ).order_by(Message.seq, Message.create_time, Message.id))
        return list(rows)
