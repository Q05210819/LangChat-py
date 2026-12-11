"""Run lifecycle: admission, streaming execution and conditional terminal state.

One run is one LangGraph invocation plus one assistant message. An admission slot is held
for the whole execution and released in ``finally``; the terminal state is written with a
conditional UPDATE so cancel, timeout, failure and a process restart race to exactly one
outcome. The partial unique index on ``aigc_run`` serializes active runs per conversation.
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import Any

import httpx
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.agents.api_keys import definition_grants
from app.agents.conversations import ConversationService
from app.agents.service import resolve_agent
from app.api.errors import PlatformError
from app.api.sse import chunk_for_event
from app.auth.credentials import CredentialService
from app.auth.entities import now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.billing import entitlements, limiter, metering
from app.billing.entities import (
    METRIC_RUN,
    METRIC_RUN_CONCURRENCY,
    METRIC_TOKEN,
    SOURCE_RUNTIME,
)
from app.connectors.service import ConnectorService
from app.db import Database
from app.governance.alerts import CostAlertService
from app.governance.quota import QuotaService
from app.knowledge.retrieval import RetrievalService
from app.mcp.service import McpService
from app.models.service import ModelService
from app.models.types import ModelChunk, ModelMessage, SamplingParams, Usage
from app.observability.usage import record_model_call, usage_dict
from app.runtime.admission import Admission
from app.runtime.context import (
    RunContext,
    estimate_tokens,
    merge_turns,
    trim_messages,
)
from app.runtime.entities import (
    ACTIVE_RUN_STATUSES,
    Conversation,
    Message,
    Run,
    RunEventRow,
)
from app.runtime.graph import build_graph
from app.runtime.types import RunCancelled, RunEvent, RunInput, RunResult
from app.settings import Settings
from app.skills.service import SkillService
from app.tenancy.context import tenant_bypass
from app.tools.mcp import McpManager
from app.tools.registry import merge_registries
from app.tools.skills import build_action_registry, build_skill_registry

logger = logging.getLogger(__name__)


@dataclass
class PreparedRun:
    context: RunContext
    conversation_id: str
    assistant_seq: int
    # Billing admission: the tenant/principal the run belongs to, the concurrency bounds
    # resolved from the plan at start, and the token estimate to release at finalize.
    organization_id: str = ''
    subject_id: str = ''
    admission_global_limit: int = 0
    admission_principal_limit: int = 0
    estimated_tokens: int = 0

    @property
    def admission_key(self) -> str:
        return f'{self.organization_id}:{self.subject_id}'


class RunHandle:
    """Consumer-facing handle: iterate events, collect a result, or cancel."""

    def __init__(self, service: 'RunService', run_id: str, prepared: PreparedRun):
        self.service = service
        self.run_id = run_id
        self.prepared = prepared
        self.queue: asyncio.Queue[RunEvent | None] = asyncio.Queue()
        self.cancel_event = asyncio.Event()
        self.emitted: list[RunEvent] = []
        self.text = ''
        self.usage: Usage | None = None
        self.finish_reason: str | None = None
        self.model_called = False
        self.started_at = now_ms()
        self.result: RunResult | None = None
        self._seq = 0
        self._task: asyncio.Task | None = None

    def emit(self, type: str, payload: dict[str, Any] | None = None) -> RunEvent:
        self._seq += 1
        event = RunEvent(run_id=self.run_id, seq=self._seq, type=type, payload=payload or {})
        self.emitted.append(event)
        self.queue.put_nowait(event)
        return event

    def _ensure_started(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(
                self.service.execute(self), name=f'run-{self.run_id}',
            )

    async def events(self) -> AsyncIterator[RunEvent]:
        self._ensure_started()
        try:
            while True:
                item = await self.queue.get()
                if item is None:
                    break
                yield item
        finally:
            if self._task is not None and not self._task.done():
                self.cancel_event.set()
                with suppress(BaseException):
                    await self._wait()

    async def collect(self) -> RunResult:
        async for _ in self.events():
            pass
        assert self.result is not None
        return self.result

    async def cancel(self) -> None:
        self.cancel_event.set()
        await self._wait()

    async def _wait(self) -> None:
        task = self._task
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=self.service.grace_seconds)
        except TimeoutError:
            task.cancel()
            with suppress(BaseException):
                await task
        except asyncio.CancelledError:
            if task.cancelled():
                return
            raise
        except Exception:
            return


class RunService:
    def __init__(self, settings: Settings, database: Database):
        self.settings = settings
        self.database = database
        self.models = ModelService(settings)
        self.conversations = ConversationService(settings)
        self.connectors = ConnectorService(settings, database)
        self.skills = SkillService(settings, database, connectors=self.connectors)
        self.mcp = McpService(credentials=CredentialService(settings))
        self.mcp_manager = McpManager(settings)
        self.admission = Admission(
            settings.global_run_limit, settings.principal_run_limit,
        )
        self.client_factory = lambda: httpx.AsyncClient()
        self.retrieval = RetrievalService(
            settings, database,
            adapter_factory=self.models.adapter,
            client_factory=lambda: self.client_factory(),
        )

    @property
    def grace_seconds(self) -> float:
        return self.settings.run_timeout_seconds + 5

    async def start(self, principal: Principal, run_input: RunInput) -> RunHandle:
        if principal.kind not in ('USER', 'API_KEY') or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        incoming = [
            ModelMessage(role=message.role, content=message.content)
            for message in run_input.messages
            if message.role in ('user', 'assistant', 'system')
        ]
        if not incoming:
            raise PlatformError('COMMON_400', 'messages 不能为空', 400)

        async with self.database.sessions.begin() as db:
            resolved = await resolve_agent(
                db, principal, run_input.agent_id, run_input.revision_id,
            )
            if principal.kind == 'API_KEY':
                # Grants come from the immutable revision that will actually run, never
                # from the request payload.
                principal = replace(
                    principal,
                    grants=definition_grants(resolved.agent_id, resolved.definition),
                )
            # Re-check every bound knowledge base at run time with the same policy entry
            # point as agents. An ORG->PRIVATE flip therefore blocks new runs immediately,
            # before any model call or retrieval happens.
            knowledge_ids = tuple(resolved.definition.get('knowledgeIds') or [])
            for knowledge_id in knowledge_ids:
                try:
                    await authorize(
                        db, principal, 'use', ResourceRef('knowledge', knowledge_id),
                    )
                except PlatformError as exc:
                    if exc.http_status == 403:
                        raise PlatformError(
                            'AGENT_KB_DENIED', '无权使用智能体绑定的知识库', 403,
                        ) from exc
                    raise
            model_id = resolved.definition.get('reasoningModelId')
            if not model_id:
                raise PlatformError('AGENT_MODEL_NOT_CONFIGURED', '智能体未配置推理模型', 400)
            model = await self.models.load(db, principal, model_id)
            if model.type not in ('CHAT', 'REASONING'):
                raise PlatformError('AGENT_MODEL_TYPE', '推理模型必须是对话或推理模型', 400)

            # Skills are resolved to immutable versions before the model is called. A
            # skill revoked or disabled after this point is still re-checked by the tool
            # executor itself, which authorizes on every document read.
            skill_ids = list(resolved.definition.get('skillIds') or [])
            pairs = (
                await self.skills.for_run(db, principal, skill_ids) if skill_ids else []
            )
            registry = None
            if pairs:
                # Skill document tools and versioned connector actions are advertised
                # together; collisions get a deterministic numeric suffix.
                registry = merge_registries(
                    build_skill_registry(principal, self.skills, pairs),
                    build_action_registry(principal, self.connectors, pairs),
                )

            mcp_ids = list(resolved.definition.get('mcpIds') or [])
            mcp_servers = (
                await self.mcp.for_run(db, principal, mcp_ids) if mcp_ids else []
            )

            first = next(
                (item.content for item in incoming if item.role == 'user'),
                incoming[-1].content,
            )
            conversation = await self.conversations.ensure_for_run(
                db, principal, resolved.agent_id, run_input.conversation_id, first,
            )
            history = [
                ModelMessage(role=row.role, content=row.message or '')
                for row in await self.conversations.history(db, conversation.id)
            ]
            context_messages, new_messages = merge_turns(history, incoming)
            system_prompt = str(resolved.definition.get('systemPrompt') or '')
            system = ModelMessage('system', system_prompt) if system_prompt else None
            model_config = resolved.definition.get('modelConfig') or {}
            sampling = SamplingParams(
                temperature=self._pick(
                    run_input.temperature, model_config.get('temperature'),
                ),
                top_p=self._pick(run_input.top_p, model_config.get('topP')),
                max_output_tokens=self._pick(
                    run_input.max_output_tokens, model_config.get('maxOutputTokens'),
                ),
            )
            reserved = sampling.max_output_tokens or model.max_token or 512
            trimmed = trim_messages(system, context_messages, model.context_window, reserved)
            messages = tuple(([system] if system else []) + trimmed)

            now = now_ms()
            run = Run(
                organization_id=principal.organization_id,
                principal_id=principal.user_id,
                agent_id=resolved.agent_id,
                agent_revision_id=resolved.revision_id,
                conversation_id=conversation.id,
                parent_run_id=run_input.parent_run_id,
                api_key_id=principal.subject_id if principal.kind == 'API_KEY' else None,
                status='QUEUED',
                model=model.model,
                deadline_at=now + self.settings.run_timeout_seconds * 1000,
                create_time=now,
                update_time=now,
            )
            db.add(run)
            try:
                await db.flush()
            except IntegrityError as exc:
                raise PlatformError('RUN_CONFLICT', '该会话已有运行中的请求', 409) from exc

            # Reserve quota at admission, inside the same transaction that creates the run.
            # A quota rejection (or a missing price snapshot for a cost cap) refuses the
            # call here rather than overspending later.
            estimated_tokens = sum(estimate_tokens(item.content) for item in messages) + reserved

            # Plan entitlements: refuse a stopped subscription, charge the run count and
            # hold the token estimate so concurrent admissions cannot both think the
            # monthly token budget is free. All of this shares the run-creation transaction.
            await entitlements.status_gate(db, principal.organization_id)
            plan = await entitlements.resolve_plan(db, principal.organization_id)
            for metric, quantity, suffix in (
                (METRIC_RUN, 1, 'admit'),
                (METRIC_TOKEN, estimated_tokens, 'token-reserve'),
            ):
                await entitlements.check_available(
                    db, principal.organization_id, metric, quantity, plan=plan,
                )
                await entitlements.reserve(
                    db, organization_id=principal.organization_id, metric=metric,
                    quantity=quantity, idempotency_key=f'run:{run.id}:{suffix}',
                    source=SOURCE_RUNTIME, run_id=run.id,
                    resource_type='run', resource_id=run.id,
                )
            concurrency = await entitlements.get_quota(
                db, plan, METRIC_RUN_CONCURRENCY,
            )
            admission_global_limit = (
                int(concurrency.limit_value)
                if concurrency is not None and concurrency.limit_value >= 0
                else self.settings.global_run_limit
            )

            # Reserved governance quota stays: it is a separate, operator-defined cap.
            await QuotaService(self.settings, self.database).reserve(
                db, principal, run_id=run.id,
                estimated_tokens=estimated_tokens,
                billing_type=model.billing_type,
                input_price=model.input_price,
                output_price=model.output_price,
                times_price=model.times_price,
            )

            seq = await self.conversations.last_seq(db, conversation.id)
            attachments_json = (
                json.dumps(list(run_input.attachments), ensure_ascii=False)
                if run_input.attachments else None
            )
            last_user_index = next(
                (
                    index for index in range(len(new_messages) - 1, -1, -1)
                    if new_messages[index].role == 'user'
                ),
                None,
            )
            for index, message in enumerate(new_messages):
                seq += 1
                db.add(Message(
                    organization_id=principal.organization_id,
                    conversation_id=conversation.id,
                    agent_id=resolved.agent_id,
                    user_id=principal.user_id,
                    chat_id=run.id,
                    seq=seq,
                    role=message.role,
                    message=message.content,
                    type='text',
                    attachments=(
                        attachments_json if index == last_user_index else None
                    ),
                    create_time=now,
                ))
            assistant_seq = seq + 1

            client = self.client_factory()
            try:
                adapter = await self.models.adapter(db, model, client)
            except BaseException:
                await client.aclose()
                raise
            await db.flush()
            run_id = run.id
            conversation_id = conversation.id

        context = RunContext(
            run_id=run_id,
            principal=principal,
            agent=resolved,
            conversation_id=conversation_id,
            model=model,
            messages=messages,
            sampling=sampling,
            adapter=adapter,
            client=client,
            knowledge_ids=knowledge_ids,
            retrieval=self.retrieval,
            tools=registry,
            mcp_servers=tuple(mcp_servers),
            mcp_manager=self.mcp_manager,
        )
        prepared = PreparedRun(
            context=context,
            conversation_id=conversation_id,
            assistant_seq=assistant_seq,
            organization_id=principal.organization_id,
            subject_id=principal.subject_id,
            admission_global_limit=admission_global_limit,
            admission_principal_limit=self.settings.principal_run_limit,
            estimated_tokens=estimated_tokens,
        )
        return RunHandle(self, run_id, prepared)

    @staticmethod
    def _pick(explicit: Any, configured: Any) -> Any:
        return explicit if explicit is not None else configured

    async def execute(self, handle: RunHandle) -> None:
        prepared = handle.prepared
        mcp_run = None
        if limiter.lease_store_configured():
            slot = limiter.admission_slot(
                organization_id=prepared.organization_id,
                subject_id=prepared.subject_id,
                global_limit=prepared.admission_global_limit,
                principal_limit=prepared.admission_principal_limit,
            )
        else:
            # Single process: the in-memory semaphores are the admission bound.
            slot = self.admission.slot(prepared.admission_key)
        try:
            async with slot:
                context = prepared.context
                if context.mcp_servers and context.mcp_manager is not None:
                    # Sessions are opened and closed in this task, so a session is never
                    # reused across runs or shared between principals.
                    mcp_run = await context.mcp_manager.open_run(list(context.mcp_servers))
                    registry = merge_registries(
                        context.tools, mcp_run.registry,
                        max_result_chars=self.settings.tool_result_max_chars,
                    )
                    prepared.context = replace(context, tools=registry)
                # Attribute every provider call made by the graph to this run.
                with metering.metering_context(
                    organization_id=prepared.organization_id,
                    run_id=handle.run_id,
                    principal_id=prepared.subject_id,
                    source=SOURCE_RUNTIME,
                    scene='AGENT_CHAT',
                ):
                    await self._drive(handle, prepared)
        finally:
            if mcp_run is not None:
                with suppress(BaseException):
                    await mcp_run.aclose()
            with suppress(BaseException):
                await prepared.context.client.aclose()
            handle.queue.put_nowait(None)

    async def _drive(self, handle: RunHandle, prepared: PreparedRun) -> None:
        started = now_ms()
        async with self.database.sessions.begin() as db:
            result = await db.execute(update(Run).where(
                Run.id == handle.run_id, Run.status.in_(ACTIVE_RUN_STATUSES),
            ).values(status='RUNNING', started_at=started, update_time=started))
            if (result.rowcount or 0) == 0:
                return
        try:
            async with asyncio.timeout(self.settings.run_timeout_seconds):
                await self._stream(handle, prepared)
        except TimeoutError:
            handle.emit('timeout', {'code': 'RUN_TIMEOUT', 'message': '运行超时'})
            await self._finalize(handle, prepared, 'TIMEOUT', 'RUN_TIMEOUT', '运行超时')
        except RunCancelled:
            handle.emit('message.stop', {'finish_reason': 'cancelled'})
            await self._finalize(handle, prepared, 'CANCELLED', 'RUN_CANCELLED', '运行已取消')
        except PlatformError as exc:
            timeout = exc.code == 'MODEL_TIMEOUT'
            handle.emit(
                'timeout' if timeout else 'error',
                {'code': exc.code, 'message': exc.message},
            )
            await self._finalize(
                handle, prepared, 'TIMEOUT' if timeout else 'FAILED', exc.code, exc.message,
            )
        except Exception:
            handle.emit('error', {'code': 'COMMON_500', 'message': '系统异常'})
            await self._finalize(handle, prepared, 'FAILED', 'COMMON_500', '系统异常')
        else:
            await self._finalize(handle, prepared, 'COMPLETED')

    async def _stream(self, handle: RunHandle, prepared: PreparedRun) -> None:
        context = prepared.context
        handle.emit('log.delta', {'detail': {'conversation_id': prepared.conversation_id}})
        handle.emit('message.start', {'role': 'assistant', 'model': context.model.model})
        handle.model_called = True
        graph = build_graph(self.settings, context, handle.cancel_event)
        config = {
            'configurable': {'thread_id': handle.run_id},
            'recursion_limit': self.settings.graph_recursion_limit,
        }
        async for payload in graph.astream(
            {'run_id': handle.run_id}, config, stream_mode='custom',
        ):
            if not isinstance(payload, dict):
                continue
            if payload.get('kind') == 'rag':
                handle.emit('rag.retrieved', {
                    'items': payload.get('items') or [],
                    'status': 'completed',
                    'type': 'rag',
                })
                continue
            if payload.get('kind') == 'tool':
                event = payload.get('event')
                if event in ('tool.before', 'tool.executed'):
                    handle.emit(event, payload.get('payload') or {})
                continue
            if payload.get('kind') != 'chunk':
                continue
            chunk = payload.get('chunk')
            if not isinstance(chunk, ModelChunk):
                continue
            if chunk.type == 'TEXT' and chunk.text:
                handle.text += chunk.text
                handle.emit('message.delta', {'text': chunk.text})
            elif chunk.type == 'USAGE' and chunk.usage is not None:
                handle.usage = chunk.usage
            elif chunk.type == 'FINISH':
                handle.finish_reason = chunk.finish_reason
        handle.finish_reason = handle.finish_reason or 'stop'
        handle.emit('message.completed', {
            'conversation_id': prepared.conversation_id,
            'message_id': handle.run_id,
            'finish_reason': handle.finish_reason,
            'status': 'completed',
            'usage': usage_dict(handle.usage),
        })
        handle.emit('message.stop', {'finish_reason': handle.finish_reason})

    async def _finalize(
        self,
        handle: RunHandle,
        prepared: PreparedRun,
        status: str,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        context = prepared.context
        usage = handle.usage
        now = now_ms()
        call_amount = None
        async with self.database.sessions.begin() as db:
            result = await db.execute(update(Run).where(
                Run.id == handle.run_id, Run.status.in_(ACTIVE_RUN_STATUSES),
            ).values(
                status=status, error_code=error_code, error_message=error_message,
                finished_at=now, update_time=now,
            ))
            won = (result.rowcount or 0) == 1
            if won:
                if status == 'COMPLETED' or handle.text:
                    db.add(Message(
                        id=handle.run_id,
                        organization_id=context.principal.organization_id,
                        conversation_id=prepared.conversation_id,
                        agent_id=context.agent.agent_id,
                        user_id=context.principal.user_id,
                        chat_id=handle.run_id,
                        seq=prepared.assistant_seq,
                        role='assistant',
                        message=handle.text,
                        type='text',
                        model=context.model.model,
                        input_token=usage.prompt_tokens if usage else None,
                        output_token=usage.completion_tokens if usage else None,
                        duration=max(0, now - handle.started_at),
                        finish_reason=(
                            handle.finish_reason
                            or ('stop' if status == 'COMPLETED' else 'error')
                        ),
                        create_time=now,
                    ))
                await db.execute(update(Conversation).where(
                    Conversation.id == prepared.conversation_id,
                ).values(update_time=now))
            for event in handle.emitted:
                db.add(RunEventRow(
                    run_id=handle.run_id,
                    organization_id=context.principal.organization_id,
                    principal_id=context.principal.user_id,
                    agent_id=context.agent.agent_id,
                    conversation_id=prepared.conversation_id,
                    chat_id=handle.run_id,
                    message_id=handle.run_id,
                    seq=event.seq,
                    type=event.type,
                    schema_version=event.schema_version,
                    payload=json.dumps(chunk_for_event(event), ensure_ascii=False),
                    create_time=now,
                ))
            if handle.model_called:
                call_row = record_model_call(
                    db,
                    run_id=handle.run_id,
                    organization_id=context.principal.organization_id,
                    model_id=context.model.id,
                    model_name=context.model.name,
                    provider=context.model.provider,
                    model=context.model.model,
                    call_type='CHAT',
                    scene='AGENT_CHAT',
                    billing_type=context.model.billing_type,
                    input_price=context.model.input_price,
                    output_price=context.model.output_price,
                    times_price=context.model.times_price,
                    usage=usage,
                    latency_ms=max(0, now - handle.started_at),
                    status='SUCCESS' if status == 'COMPLETED' else 'ERROR',
                    error_code=error_code,
                )
                call_amount = call_row.amount
            await db.flush()
        # Settlement runs after the run's terminal state is committed, so a settlement or
        # alert failure can never roll back the model-call billing row. Unknown usage keeps
        # the reservation for manual reconciliation; it is never settled as zero.
        try:
            async with self.database.sessions.begin() as governance_db:
                quotas = QuotaService(self.settings, self.database)
                # Return the token hold; the adapter already wrote the actual tokens, so
                # the ledger nets to real usage. A run that never reserved (no plan) is a
                # silent no-op.
                await entitlements.release(
                    governance_db,
                    organization_id=context.principal.organization_id,
                    metric=METRIC_TOKEN,
                    quantity=prepared.estimated_tokens,
                    reserved_key=f'run:{handle.run_id}:token-reserve',
                    idempotency_key=f'run:{handle.run_id}:token-reserve-release',
                    source=SOURCE_RUNTIME, run_id=handle.run_id,
                    resource_type='run', resource_id=handle.run_id,
                )
                if handle.model_called:
                    await quotas.settle(
                        governance_db, run_id=handle.run_id,
                        usage=usage, amount=call_amount,
                    )
                    await CostAlertService(
                        self.settings, self.database,
                    ).evaluate(
                        governance_db, context.principal.organization_id,
                    )
                else:
                    await quotas.release(governance_db, run_id=handle.run_id)
        except Exception:
            logger.exception('governance settlement failed for run %s', handle.run_id)
        handle.result = RunResult(
            run_id=handle.run_id,
            conversation_id=prepared.conversation_id,
            message_id=handle.run_id if won else None,
            status=status,
            content=handle.text,
            finish_reason=handle.finish_reason,
            usage=usage_dict(usage),
            model=context.model.model,
            error_code=error_code,
            error_message=error_message,
        )


async def interrupt_stale_runs(database: Database) -> int:
    """Mark runs left QUEUED/RUNNING by a previous process as interrupted.

    Tools are never replayed blindly: a run whose process died has an unknown side-effect
    state, so the only safe transition is to a terminal INTERRUPTED status.
    """
    now = now_ms()
    # Every tenant's runs died with the previous process, so recovery is
    # deliberately cross-tenant; it only moves rows to a terminal status.
    with tenant_bypass('startup recovery: interrupt runs orphaned by a previous process'):
        async with database.sessions.begin() as db:
            result = await db.execute(update(Run).where(
                Run.status.in_(ACTIVE_RUN_STATUSES),
            ).values(
                status='INTERRUPTED',
                error_code='RUN_INTERRUPTED',
                error_message='服务重启，运行已中断',
                finished_at=now,
                update_time=now,
            ))
            return result.rowcount or 0
