"""Chat HTTP contract: conversation CRUD, completions and stored-event replay.

Authentication runs in its own short session: a streaming response must not keep a
database transaction open for the lifetime of the SSE connection.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.conversations import (
    ConversationInput,
    ConversationUpdate,
    conversation_dto,
    event_dto,
    message_dto,
)
from app.api.errors import PlatformError, ok
from app.api.sse import platform_sse
from app.auth import service as auth_service
from app.auth.service import Identity
from app.models.types import ModelMessage
from app.runtime.schemas import ChatCompletionInput, ChatResultDTO, UsageDTO
from app.runtime.types import RunInput
from app.tenancy.context import set_context

router = APIRouter(tags=['chat'])


async def identity(request: Request) -> Identity:
    async with request.app.state.database.sessions() as db:
        identity = await auth_service.authenticate(
            db, request.headers.get('Authorization'), request.app.state.settings,
        )
    set_context(identity.principal.organization_id, identity.principal.account_id or '')
    return identity


Current = Annotated[Identity, Depends(identity)]


async def transaction(request: Request):
    try:
        async with request.app.state.database.sessions.begin() as db:
            yield db
    except IntegrityError as exc:
        raise PlatformError('COMMON_400', '数据重复或关联约束不满足') from exc


DB = Annotated[AsyncSession, Depends(transaction, scope='function')]


@router.post('/api/v1/chat/conversations')
async def create_conversation(
    body: ConversationInput, request: Request, db: DB, current: Current,
):
    conversations = request.app.state.run_service.conversations
    row = await conversations.create(db, current.principal, body)
    return ok(conversation_dto(row))


@router.get('/api/v1/chat/conversations')
async def list_conversations(
    request: Request,
    db: DB,
    current: Current,
    agent_id: str | None = Query(None, alias='agentId'),
):
    conversations = request.app.state.run_service.conversations
    rows = await conversations.list(db, current.principal, agent_id)
    return ok([conversation_dto(row) for row in rows])


@router.put('/api/v1/chat/conversations/{conversation_id}')
async def rename_conversation(
    conversation_id: str, body: ConversationUpdate, request: Request, db: DB, current: Current,
):
    conversations = request.app.state.run_service.conversations
    await conversations.rename(db, current.principal, conversation_id, body.title)
    return ok(True)


@router.delete('/api/v1/chat/conversations/{conversation_id}')
async def delete_conversation(
    conversation_id: str, request: Request, db: DB, current: Current,
):
    conversations = request.app.state.run_service.conversations
    await conversations.delete(db, current.principal, conversation_id)
    return ok(True)


@router.get('/api/v1/chat/conversations/{conversation_id}/messages')
async def conversation_messages(
    conversation_id: str, request: Request, db: DB, current: Current,
):
    conversations = request.app.state.run_service.conversations
    rows = await conversations.messages(db, current.principal, conversation_id)
    return ok([message_dto(row) for row in rows])


@router.post('/api/v1/chat/completions')
async def completions(body: ChatCompletionInput, request: Request, current: Current):
    if body.model is not None:
        # The agent revision is the only source of the model; accepting a per-request
        # override would bypass the tenant's model allowlist and cost snapshot.
        raise PlatformError('MODEL_OVERRIDE_UNSUPPORTED', '暂不支持覆盖模型', 400)
    service = request.app.state.run_service
    run_input = RunInput(
        agent_id=body.agent_id,
        conversation_id=body.conversation_id,
        revision_id=body.revision_id,
        messages=[
            ModelMessage(role=message.role, content=message.content)
            for message in body.messages
        ],
        attachments=tuple(body.attachments or ()),
        temperature=body.temperature,
        top_p=body.top_p,
        max_output_tokens=body.max_output_tokens,
    )
    handle = await service.start(current.principal, run_input)
    if body.stream:
        return StreamingResponse(
            platform_sse(handle.events()),
            media_type='text/event-stream',
            headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
        )
    result = await handle.collect()
    if result.status != 'COMPLETED':
        raise PlatformError(
            result.error_code or 'RUN_FAILED', result.error_message or '运行失败', 502,
        )
    return ok(ChatResultDTO(
        conversation_id=result.conversation_id,
        message_id=result.message_id,
        content=result.content,
        finish_reason=result.finish_reason,
        usage=UsageDTO(**result.usage) if result.usage else None,
        model=result.model,
    ))


@router.get('/api/v1/aigc/message-events')
async def message_events(
    request: Request,
    db: DB,
    current: Current,
    chat_id: str | None = Query(None, alias='chatId'),
    conversation_id: str | None = Query(None, alias='conversationId'),
    message_id: str | None = Query(None, alias='messageId'),
    event_name: str | None = Query(None, alias='eventName'),
):
    conversations = request.app.state.run_service.conversations
    rows = await conversations.events(
        db, current.principal, chat_id=chat_id, conversation_id=conversation_id,
        message_id=message_id, event_name=event_name,
    )
    return ok([event_dto(row) for row in rows])
