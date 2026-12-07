"""Durable workflow runs: job-driven execution, checkpoints, events and resume.

A workflow run is an ``aigc_run`` row plus one ``aigc_job`` row of kind ``run.execute``.
The API only creates rows and schedules the job after the transaction commits; execution
happens in the job handler, never in the request process. LangGraph checkpoints live in
the official Postgres saver tables (managed by migration 0014); ``aigc_run_checkpoint_ref``
is the small index the API reads to decide whether a run may resume.

Events are persisted as the versioned envelope
``{schemaVersion,runId,seq,eventId,createdAt,type,data}`` with a per-run strictly
increasing ``seq``. The SSE replay endpoint reads those rows, so a page never needs a
second streaming protocol. Event rows are flushed in bounded batches; the terminal
transition keeps the phase-1 conditional UPDATE so cancel, timeout and failure race to
exactly one outcome.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import asynccontextmanager, suppress
from typing import Any
from uuid import uuid4

import jsonschema
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.entities import Agent, AgentRevision
from app.api.errors import PlatformError
from app.auth import service as auth_service
from app.auth.entities import User, now_ms
from app.auth.policy import ResourceRef, authorize
from app.auth.principal import Principal
from app.billing import metering
from app.billing.entities import SOURCE_WORKFLOW
from app.db import Database
from app.jobs.entities import Job
from app.jobs.registry import JobContext, JobResult
from app.models.entities import Model
from app.models.service import ModelService, parse_config
from app.models.types import ModelMessage, SamplingParams
from app.runtime.entities import (
    Conversation,
    Run,
    RunCheckpointRef,
    RunEventRow,
)
from app.runtime.service import RunService
from app.runtime.types import (
    TERMINAL_RUN_STATUSES,
    RunCancelled,
    RunEvent,
    RunInput,
)
from app.settings import Settings
from app.tenancy.entities import CheckpointThread
from app.workflows.compiler import WorkflowRuntime, compile_workflow
from app.workflows.entities import Workflow, WorkflowRevision
from app.workflows.schemas import (
    RUN_TERMINAL_STATUSES,
    WorkflowEventPageDTO,
    WorkflowRunDTO,
    WorkflowRunEventDTO,
    WorkflowRunResumeInput,
    WorkflowTestRunInput,
)
from app.workflows.service import (
    _primary_department,
    parse_definition,
    validate_variable_values,
)
from app.workflows.validator import definition_variables

JOB_KIND = 'run.execute'
PAYLOAD_VERSION = 1
RESUME_STATE_VERSION = 1
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 3600
EVENT_BATCH_SIZE = 20
EVENT_FLUSH_SECONDS = 0.2
CANCEL_POLL_SECONDS = 1.0


def _state(run: Run) -> dict[str, Any]:
    try:
        parsed = json.loads(run.resume_state or '{}')
    except json.JSONDecodeError:
        parsed = {}
    if not isinstance(parsed, dict) or parsed.get('schemaVersion') != RESUME_STATE_VERSION:
        parsed = {'schemaVersion': RESUME_STATE_VERSION}
    parsed.setdefault('variables', {})
    parsed.setdefault('pendingApproval', None)
    parsed.setdefault('decision', None)
    parsed.setdefault('usedApprovalKeys', [])
    return parsed


def _effective_variables(definition: dict, values: dict[str, Any]) -> dict[str, Any]:
    result = dict(values or {})
    for item in definition_variables(definition):
        if not isinstance(item, dict):
            continue
        name = item.get('name')
        if (
            isinstance(name, str)
            and name not in result
            and item.get('default') is not None
        ):
            result[name] = item['default']
    return result


def _psycopg_dsn(url: str) -> str:
    """The saver connects through psycopg, not SQLAlchemy, so strip the driver suffix."""
    return re.sub(r'^postgresql\+[A-Za-z0-9_]+://', 'postgresql://', url, flags=re.I)


def _is_postgres(settings: Settings) -> bool:
    return settings.database_url.startswith('postgresql')


def _run_event(row: RunEventRow) -> RunEvent:
    try:
        envelope = json.loads(row.payload or '{}')
    except json.JSONDecodeError:
        envelope = {}
    if not isinstance(envelope, dict):
        envelope = {}
    return RunEvent(
        run_id=row.run_id,
        seq=int(envelope.get('seq') or row.seq),
        type=str(envelope.get('type') or row.type),
        payload=dict(envelope.get('data') or {}),
        schema_version=int(envelope.get('schemaVersion') or row.schema_version or 1),
        event_id=str(envelope.get('eventId') or ''),
        created_at=int(envelope.get('createdAt') or row.create_time),
    )


class _EventSink:
    """Per-run sequence allocator with bounded batch flush.

    ``seq`` starts at the current maximum so a retried attempt continues the sequence
    instead of colliding with already persisted rows.
    """

    def __init__(
        self, database: Database, run: Run, start_seq: int,
        batch_size: int = EVENT_BATCH_SIZE,
    ):
        self.database = database
        self.run = run
        self._seq = start_seq
        self._pending: list[dict[str, Any]] = []
        self._batch_size = batch_size
        self._last_flush = time.monotonic()

    @property
    def seq(self) -> int:
        return self._seq

    async def emit(self, type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        self._seq += 1
        envelope = {
            'schemaVersion': 1,
            'runId': self.run.id,
            'seq': self._seq,
            'eventId': uuid4().hex,
            'createdAt': now_ms(),
            'type': type,
            'data': data or {},
        }
        self._pending.append(envelope)
        if (
            len(self._pending) >= self._batch_size
            or time.monotonic() - self._last_flush >= EVENT_FLUSH_SECONDS
        ):
            await self.flush()
        return envelope

    async def flush(self) -> None:
        rows, self._pending = self._pending, []
        if not rows:
            return
        async with self.database.sessions.begin() as db:
            for envelope in rows:
                db.add(RunEventRow(
                    run_id=self.run.id,
                    organization_id=self.run.organization_id,
                    principal_id=self.run.principal_id,
                    agent_id=self.run.agent_id,
                    conversation_id=self.run.conversation_id,
                    chat_id=self.run.id,
                    message_id=self.run.id,
                    seq=int(envelope['seq']),
                    type=str(envelope['type']),
                    schema_version=1,
                    payload=json.dumps(envelope, ensure_ascii=False),
                    create_time=int(envelope['createdAt']),
                ))
        self._last_flush = time.monotonic()


class WorkflowRunService:
    def __init__(
        self, settings: Settings, database: Database,
        run_service: RunService | None = None,
    ):
        self.settings = settings
        self.database = database
        self.run_service = run_service or RunService(settings, database)
        self.models = ModelService(settings)
        # Non-Postgres deployments (tests) keep checkpoints in process memory. This is a
        # deliberate local fallback only: on PostgreSQL a missing saver is a hard error,
        # never a silent InMemorySaver downgrade.
        self._memory_savers: dict[str, Any] = {}
        # CD-02: one long-lived saver (and its connection pool) per worker/process, created
        # lazily on first use and reused across runs. ``_saver_lock`` makes the lazy
        # creation race-free when concurrent runs start together.
        self._saver: Any | None = None
        self._saver_pool: Any | None = None
        self._saver_lock = asyncio.Lock()

    # ------------------------------------------------------------------ creation

    async def create_run(
        self, db: AsyncSession, principal: Principal, workflow_id: str,
        body: WorkflowTestRunInput,
    ) -> tuple[Run, str]:
        workflow = await self.workflows().load_visible(db, principal, workflow_id)
        await authorize(db, principal, 'use', ResourceRef('workflow', workflow.id))
        if workflow.status != 'PUBLISHED' or not workflow.current_revision_id:
            raise PlatformError('WORKFLOW_NOT_PUBLISHED', '工作流尚未发布', 409)
        revision = await db.get(WorkflowRevision, workflow.current_revision_id)
        if revision is None:
            raise PlatformError('WORKFLOW_EMPTY', '工作流没有版本', 400)
        return await self._create_run(db, principal, workflow, revision, body)

    async def create_test_run(
        self, db: AsyncSession, principal: Principal, workflow_id: str,
        body: WorkflowTestRunInput,
    ) -> tuple[Run, str]:
        workflow = await self.workflows().load_visible(db, principal, workflow_id)
        await authorize(db, principal, 'use', ResourceRef('workflow', workflow.id))
        revision = await self.workflows().current_revision(db, workflow)
        return await self._create_run(db, principal, workflow, revision, body)

    async def _create_run(
        self, db: AsyncSession, principal: Principal, workflow: Workflow,
        revision: WorkflowRevision, body: WorkflowTestRunInput,
    ) -> tuple[Run, str]:
        if principal.kind != 'USER' or not principal.user_id:
            raise PlatformError('AUTH_403', '无权限访问', 403)
        definition = parse_definition(revision.definition_json)
        values = dict(body.variables or {})
        validate_variable_values(definition, values)
        variables = _effective_variables(definition, values)
        conversation_id = await self._conversation_id(db, principal, body.conversation_id)

        now = now_ms()
        run = Run(
            id=uuid4().hex,
            organization_id=principal.organization_id,
            principal_id=principal.user_id,
            agent_id=None,
            agent_revision_id=None,
            conversation_id=conversation_id,
            department_id=await _primary_department(db, principal.user_id),
            workflow_revision_id=revision.id,
            parent_run_id=None,
            status='QUEUED',
            deadline_at=now + self.settings.run_timeout_seconds * 1000,
            create_time=now,
            update_time=now,
        )
        run.checkpoint_thread_id = run.id
        run.resume_state = json.dumps({
            'schemaVersion': RESUME_STATE_VERSION,
            'variables': variables,
            'pendingApproval': None,
            'decision': None,
            'usedApprovalKeys': [],
        }, ensure_ascii=False)
        db.add(run)
        # Record the checkpoint thread in a mapping table that survives the run row, so a
        # tenant purge can still locate and drop the LangGraph saver rows after runs are
        # cascade-deleted. The thread id is unique per run; a resume reuses the same run.
        db.add(CheckpointThread(
            organization_id=principal.organization_id,
            thread_id=run.checkpoint_thread_id,
            run_id=run.id,
            scope='WORKFLOW',
            created_at=now,
        ))
        job = self._job(principal, run.id, 'start')
        db.add(job)
        await db.flush()
        return run, job.id

    def _job(self, principal: Principal, run_id: str, action: str) -> Job:
        return Job(
            organization_id=principal.organization_id,
            kind=JOB_KIND,
            status='queued',
            payload=json.dumps({
                'schemaVersion': PAYLOAD_VERSION, 'runId': run_id, 'action': action,
            }),
            attempt=0,
            max_attempts=self.settings.job_max_attempts,
            available_at=now_ms(),
            progress=0,
            creator=principal.subject_id,
            updater=principal.subject_id,
        )

    async def _conversation_id(
        self, db: AsyncSession, principal: Principal, conversation_id: str | None,
    ) -> str | None:
        if not conversation_id:
            return None
        row = await db.get(Conversation, conversation_id)
        if (
            row is None
            or row.organization_id != principal.organization_id
            or row.owner_id != principal.user_id
        ):
            raise PlatformError('COMMON_404', '会话不存在', 404)
        return row.id

    def workflows(self):
        # Imported lazily to avoid a service <-> execution import cycle at module load.
        from app.workflows.service import WorkflowService

        return WorkflowService(self.settings)

    # ------------------------------------------------------------------ job entry

    async def execute_job(self, context: JobContext) -> JobResult:
        payload = context.payload or {}
        run_id = payload.get('runId')
        action = payload.get('action')
        if (
            payload.get('schemaVersion') != PAYLOAD_VERSION
            or not isinstance(run_id, str) or not run_id
            or action not in ('start', 'resume')
        ):
            # A malformed payload can never become valid on retry.
            return JobResult(status='handled')
        try:
            await self.execute_run(context, run_id, action)
        except Exception:
            # execute_run records the terminal state itself; anything escaping means the
            # attempt died (lease expiry/reconciler decides about a retry).
            raise
        return JobResult(status='handled')

    # ------------------------------------------------------------------ execution

    async def execute_run(self, context: JobContext, run_id: str, action: str) -> None:
        failure: tuple[str, str] | None = None
        adapter = None
        client = None
        async with self.database.sessions.begin() as db:
            job = await db.get(Job, context.job_id)
            if (
                job is None
                or job.status != 'running'
                or job.attempt_token != context.attempt_token
            ):
                return
            run = await db.get(Run, run_id)
            if run is None or run.organization_id != context.organization_id:
                return
            if run.status in TERMINAL_RUN_STATUSES:
                return
            previous = run.status
            ref = await db.get(RunCheckpointRef, run.id)
            if action == 'resume' and ref is None:
                failure = ('RUN_NOT_RESUMABLE', '运行没有可恢复的检查点')
            else:
                allowed = (
                    ('QUEUED', 'RUNNING', 'INTERRUPTED')
                    if action == 'start'
                    else ('WAITING_APPROVAL', 'INTERRUPTED', 'RUNNING')
                )
                if previous not in allowed:
                    return
                result = await db.execute(update(Run).where(
                    Run.id == run.id, Run.status.in_(allowed),
                ).values(
                    status='RUNNING',
                    started_at=func.coalesce(Run.started_at, now_ms()),
                    update_time=now_ms(),
                ))
                if (result.rowcount or 0) == 0:
                    return
                state = _state(run)
                revision = await db.get(WorkflowRevision, run.workflow_revision_id)
                if revision is None:
                    failure = ('WORKFLOW_EMPTY', '工作流版本已不存在')
                else:
                    definition = parse_definition(revision.definition_json)
                    user = await db.get(User, run.principal_id)
                    if user is None or user.status != 1:
                        failure = ('AUTH_401', '运行主体已不可用')
                    else:
                        identity = await auth_service.identity(db, user)
                        principal = identity.principal
                        try:
                            model = await self._resolve_model(db, principal, definition)
                        except PlatformError as exc:
                            failure = (exc.code, exc.message)
                        else:
                            run.model = model.model
                            thread_id = run.checkpoint_thread_id or run.id
                            run.checkpoint_thread_id = thread_id
                            start_seq = int(await db.scalar(select(func.coalesce(
                                func.max(RunEventRow.seq), 0,
                            )).where(RunEventRow.run_id == run.id)) or 0)
                            run_id_value = run.id
                            organization_id = run.organization_id
                            principal_id = run.principal_id
                            conversation_id = run.conversation_id
                            attempt = context.attempt
                            decision = (
                                state.get('decision') if action == 'resume' else None
                            )
                            pending = state.get('pendingApproval')
                            variables = state.get('variables') or {}
                            client = self.run_service.client_factory()
                            try:
                                adapter = await self.models.adapter(
                                    db, model, client,
                                )
                            except BaseException:
                                await client.aclose()
                                client = None
                                raise
        if failure is not None:
            await self._fail_run_id(run_id, *failure)
            await self._emit_failure_event(run_id, failure[0])
            return

        sink = _EventSink(
            self.database,
            _RunView(run_id_value, organization_id, principal_id, None, conversation_id),
            start_seq,
        )
        cancel = asyncio.Event()
        watcher = asyncio.create_task(self._watch_cancel(run_id_value, cancel))
        try:
            runtime = WorkflowRuntime(
                run_id=run_id_value,
                principal=principal,
                definition=definition,
                variables=variables,
                adapter=adapter,
                sampling=SamplingParams(),
                cancel=cancel,
                retrieval=self.run_service.retrieval,
                tools=None,
                child_runner=self._child_runner(run_id_value, principal),
                tool_timeout_seconds=self.settings.tool_timeout_seconds,
            )
            async with self._checkpointer(thread_id) as checkpointer:
                graph = compile_workflow(runtime, checkpointer)
                config = {
                    'configurable': {'thread_id': thread_id},
                    'recursion_limit': self.settings.workflow_max_steps + 2,
                }
                with metering.metering_context(
                    organization_id=organization_id,
                    run_id=run_id_value,
                    principal_id=principal_id,
                    source=SOURCE_WORKFLOW,
                    scene='WORKFLOW',
                ):
                    await self._drive(
                        graph, config, sink, cancel, run_id_value, attempt,
                        definition, state, pending, decision, action, previous,
                        thread_id,
                    )
        except RunCancelled:
            await self._terminal(
                run_id_value, 'CANCELLED', 'RUN_CANCELLED', '运行已取消',
                sink, 'run.failed', {'errorCode': 'RUN_CANCELLED'},
            )
        except PlatformError as exc:
            status = 'TIMEOUT' if exc.code in ('RUN_TIMEOUT', 'MODEL_TIMEOUT') else 'FAILED'
            await self._terminal(
                run_id_value, status, exc.code, exc.message,
                sink, 'run.failed', {'errorCode': exc.code},
            )
        except TimeoutError:
            await self._terminal(
                run_id_value, 'TIMEOUT', 'RUN_TIMEOUT', '运行超时',
                sink, 'run.failed', {'errorCode': 'RUN_TIMEOUT'},
            )
        except Exception as exc:  # GraphRecursionError and unexpected node failures
            code = 'WORKFLOW_STEP_LIMIT' if type(exc).__name__ == 'GraphRecursionError' else 'COMMON_500'
            message = '超出最大步数' if code == 'WORKFLOW_STEP_LIMIT' else '系统异常'
            await self._terminal(
                run_id_value, 'FAILED', code, message,
                sink, 'run.failed', {'errorCode': code},
            )
        finally:
            watcher.cancel()
            with suppress(asyncio.CancelledError):
                await watcher
            with suppress(BaseException):
                await sink.flush()
            with suppress(BaseException):
                if client is not None:
                    await client.aclose()

    async def _drive(
        self, graph, config: dict, sink: _EventSink, cancel: asyncio.Event,
        run_id: str, attempt: int, definition: dict, state: dict,
        pending: dict | None, decision: dict | None, action: str, previous: str,
        thread_id: str,
    ) -> None:
        # A retried start job that finds a pending interrupt must not re-invoke the graph:
        # the run is waiting for a human decision, not for another execution.
        snapshot = await graph.aget_state(config)
        if snapshot is not None and snapshot.next and action == 'start' and previous in (
            'INTERRUPTED', 'RUNNING', 'WAITING_APPROVAL',
        ):
            await self._mark_interrupted(
                run_id, sink, snapshot, state, previous, thread_id,
            )
            return

        if action == 'resume' and decision:
            pending = pending or {}
            await sink.emit('run.resumed', {
                'nodeId': pending.get('nodeId'),
                'approvalId': pending.get('approvalId'),
            })
            graph_input: Any = {
                'decision': decision.get('decision'),
                'values': decision.get('values') or {},
            }
            from langgraph.types import Command

            graph_input = Command(resume=graph_input)
        elif previous in ('INTERRUPTED', 'RUNNING') and await self._has_checkpoint(
            config, graph,
        ):
            # Continue from the last committed checkpoint; completed nodes are not rerun.
            graph_input = None
        else:
            graph_input = {'variables': state.get('variables') or {}}

        async with asyncio.timeout(self.settings.run_timeout_seconds):
            async for payload in graph.astream(
                graph_input, config, stream_mode='custom',
            ):
                if cancel.is_set():
                    raise RunCancelled('run cancelled')
                if not isinstance(payload, dict):
                    continue
                kind = payload.get('kind')
                if kind == 'workflow.node':
                    event = payload.get('event')
                    if event not in ('started', 'completed'):
                        continue
                    await sink.emit(f'workflow.node.{event}', {
                        'nodeId': payload.get('nodeId'),
                        'nodeType': payload.get('nodeType'),
                        'attempt': attempt,
                    })
                    if event == 'completed':
                        await self._save_ref(graph, config, run_id, thread_id)
                    continue
                if kind == 'chunk':
                    text = payload.get('text')
                    if text:
                        await sink.emit('message.delta', {'text': text})
                    continue
                if kind == 'rag':
                    await sink.emit('rag.retrieved', {
                        'items': payload.get('items') or [],
                        'status': 'completed',
                        'type': 'rag',
                    })
                    continue

        snapshot = await graph.aget_state(config)
        await self._save_ref_from_snapshot(snapshot, run_id, thread_id)
        if snapshot is not None and snapshot.next:
            await self._mark_interrupted(
                run_id, sink, snapshot, state, previous, thread_id,
            )
            return
        await sink.flush()
        await self._terminal(
            run_id, 'COMPLETED', None, None, sink, 'run.completed', {},
        )

    async def _has_checkpoint(self, config: dict, graph) -> bool:
        try:
            snapshot = await graph.aget_state(config)
        except Exception:
            return False
        return snapshot is not None and bool(snapshot.config.get('configurable', {}).get(
            'checkpoint_id',
        ))

    async def _mark_interrupted(
        self, run_id: str, sink: _EventSink, snapshot, state: dict,
        previous: str, thread_id: str,
    ) -> None:
        payload = self._interrupt_payload(snapshot) or {}
        now = now_ms()
        timeout = payload.get('timeoutSeconds')
        deadline = now + int(
            timeout if isinstance(timeout, int) and timeout > 0
            else DEFAULT_APPROVAL_TIMEOUT_SECONDS
        ) * 1000
        approval_id = payload.get('approvalId')
        node_id = payload.get('nodeId')
        state['pendingApproval'] = {
            'approvalId': approval_id,
            'nodeId': node_id,
            'title': payload.get('title') or '',
            'inputSchema': payload.get('inputSchema') or {},
            'deadlineAt': deadline,
        }
        state['decision'] = None
        async with self.database.sessions.begin() as db:
            run = await db.get(Run, run_id)
            if run is None:
                return
            result = await db.execute(update(Run).where(
                Run.id == run_id, Run.status == 'RUNNING',
            ).values(
                status='WAITING_APPROVAL',
                resume_state=json.dumps(state, ensure_ascii=False),
                update_time=now,
            ))
            if (result.rowcount or 0) == 0:
                return
        if previous == 'WAITING_APPROVAL':
            # The approval event was already persisted by the attempt that interrupted.
            return
        checkpoint_id = (snapshot.config or {}).get('configurable', {}).get('checkpoint_id')
        await sink.emit('approval.required', {
            'nodeId': node_id,
            'approvalId': approval_id,
            'title': payload.get('title') or '',
            'inputSchema': payload.get('inputSchema') or {},
            'deadlineAt': deadline,
        })
        await sink.emit('run.interrupted', {
            'nodeId': node_id,
            'approvalId': approval_id,
            'checkpointId': checkpoint_id,
        })
        await sink.flush()

    @staticmethod
    def _interrupt_payload(snapshot) -> dict | None:
        values = [
            getattr(item, 'value', None)
            for item in (getattr(snapshot, 'interrupts', ()) or ())
        ]
        for task in getattr(snapshot, 'tasks', ()) or ():
            values.extend(
                getattr(item, 'value', None)
                for item in (getattr(task, 'interrupts', ()) or ())
            )
        for value in values:
            if isinstance(value, dict):
                return value
        return None

    async def _terminal(
        self, run_id: str, status: str, error_code: str | None,
        error_message: str | None, sink: _EventSink, event_type: str,
        data: dict[str, Any],
    ) -> None:
        now = now_ms()
        async with self.database.sessions.begin() as db:
            result = await db.execute(update(Run).where(
                Run.id == run_id, Run.status == 'RUNNING',
            ).values(
                status=status,
                error_code=error_code,
                error_message=error_message,
                finished_at=now,
                update_time=now,
            ))
            won = (result.rowcount or 0) == 1
            current = await db.scalar(select(Run.status).where(Run.id == run_id))
            existing = await db.scalar(select(func.count()).select_from(RunEventRow).where(
                RunEventRow.run_id == run_id,
                RunEventRow.type.in_(('run.completed', 'run.failed')),
            ))
        if not won:
            if current not in TERMINAL_RUN_STATUSES or (existing or 0) > 0:
                # Either another writer owns the outcome, or the run moved to a
                # non-terminal state (a fresh interrupt). Never persist a second
                # terminal event.
                await sink.flush()
                return
            # The API cancel won the conditional UPDATE without an executor watching
            # (status was RUNNING from the executor's perspective but the row was
            # already flipped); this attempt still owns the terminal event.
        await sink.emit(event_type, data)
        await sink.flush()

    async def _emit_failure_event(self, run_id: str, code: str) -> None:
        async with self.database.sessions() as db:
            run = await db.get(Run, run_id)
            if run is None:
                return
            existing = await db.scalar(select(func.count()).select_from(RunEventRow).where(
                RunEventRow.run_id == run_id,
                RunEventRow.type.in_(('run.completed', 'run.failed')),
            ))
            if existing:
                return
            start = int(await db.scalar(select(func.coalesce(
                func.max(RunEventRow.seq), 0,
            )).where(RunEventRow.run_id == run_id)) or 0)
            view = _RunView(
                run.id, run.organization_id, run.principal_id,
                run.agent_id, run.conversation_id,
            )
        sink = _EventSink(self.database, view, start)
        await sink.emit('run.failed', {'errorCode': code})
        await sink.flush()

    async def _fail_run_id(self, run_id: str, code: str, message: str) -> None:
        now = now_ms()
        async with self.database.sessions.begin() as db:
            await db.execute(update(Run).where(
                Run.id == run_id, Run.status.not_in(TERMINAL_RUN_STATUSES),
            ).values(
                status='FAILED', error_code=code, error_message=message,
                finished_at=now, update_time=now,
            ))

    async def _watch_cancel(self, run_id: str, cancel: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(CANCEL_POLL_SECONDS)
            async with self.database.sessions() as db:
                status = await db.scalar(select(Run.status).where(Run.id == run_id))
            if status in (None, 'CANCELLED'):
                cancel.set()
                return
            if status in TERMINAL_RUN_STATUSES:
                return

    async def _resolve_model(
        self, db: AsyncSession, principal: Principal, definition: dict,
    ) -> Model:
        scenes = [
            node.get('config', {}).get('routeScene')
            for node in definition.get('nodes') or []
            if isinstance(node, dict) and node.get('type') == 'model'
        ]
        models = list(await db.scalars(select(Model).where(
            Model.organization_id == principal.organization_id,
            Model.type.in_(('CHAT', 'REASONING')),
        ).order_by(Model.create_time, Model.id)))
        for scene in scenes:
            if not isinstance(scene, str) or not scene:
                continue
            for model in models:
                config = parse_config(model.config_json)
                if (
                    config.get('routeScene') == scene
                    or config.get('scene') == scene
                    or model.name == scene
                ):
                    return model
        if models:
            return models[0]
        raise PlatformError(
            'WORKFLOW_MODEL_REQUIRED', '工作流没有可用的对话模型', 400,
        )

    def _child_runner(self, parent_run_id: str, principal: Principal):
        async def run_child(revision_id: str, inputs: dict[str, Any]) -> str:
            async with self.database.sessions() as db:
                revision = await db.get(AgentRevision, revision_id)
                agent = await db.get(Agent, revision.agent_id) if revision else None
            if (
                agent is None
                or agent.organization_id != principal.organization_id
            ):
                raise PlatformError(
                    'WORKFLOW_AGENT_MISSING', f'智能体版本 {revision_id} 不存在', 400,
                )
            handle = await self.run_service.start(principal, RunInput(
                agent_id=agent.id,
                revision_id=revision_id,
                messages=[ModelMessage(
                    'user', json.dumps(inputs, ensure_ascii=False, default=str),
                )],
                parent_run_id=parent_run_id,
            ))
            result = await handle.collect()
            if result.status != 'COMPLETED':
                raise PlatformError(
                    result.error_code or 'WORKFLOW_SUBAGENT_FAILED',
                    result.error_message or '子智能体执行失败', 502,
                )
            return result.content
        return run_child

    # ------------------------------------------------------------------ checkpoints

    @asynccontextmanager
    async def _checkpointer(self, thread_id: str):
        if _is_postgres(self.settings):
            yield await self._ensure_saver()
            return
        from langgraph.checkpoint.memory import InMemorySaver

        yield self._memory_savers.setdefault(thread_id, InMemorySaver())

    async def _ensure_saver(self):
        """Return the process-wide Postgres saver, building it and its pool once.

        CD-02: the previous implementation called ``AsyncPostgresSaver.from_conn_string``
        on every run, opening and closing a brand-new psycopg connection per execution.
        Building the saver against a single ``AsyncConnectionPool`` means consecutive (and
        concurrent) runs reuse pooled connections instead of leaking one connection per
        run; the pool is released in :meth:`aclose` on application shutdown.
        """
        if self._saver is not None:
            return self._saver
        async with self._saver_lock:
            if self._saver is not None:
                return self._saver
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            from psycopg.rows import dict_row
            from psycopg_pool import AsyncConnectionPool

            pool = AsyncConnectionPool(
                conninfo=_psycopg_dsn(self.settings.database_url),
                min_size=self.settings.checkpoint_pool_min_size,
                max_size=self.settings.checkpoint_pool_max_size,
                timeout=self.settings.checkpoint_pool_timeout_seconds,
                # ``from_conn_string`` opens the connection with these options; mirror them
                # so pooled connections behave identically to the per-run ones.
                kwargs={'autocommit': True, 'prepare_threshold': 0, 'row_factory': dict_row},
                open=False,
            )
            try:
                await pool.open()
                saver = AsyncPostgresSaver(pool)
            except Exception as exc:
                try:
                    await pool.close()
                except Exception:  # pragma: no cover - best-effort cleanup on failure
                    pass
                # The durable saver is mandatory in production: refuse to run without it
                # instead of silently degrading to an in-memory checkpoint.
                raise PlatformError(
                    'RUN_CHECKPOINT_UNAVAILABLE',
                    '检查点存储不可用，拒绝启动持久化运行',
                    503,
                ) from exc
            self._saver_pool = pool
            self._saver = saver
            return saver

    async def aclose(self) -> None:
        """Release the shared checkpoint pool (idempotent).

        Wired into the FastAPI lifespan shutdown so a worker process exits without leaving
        pooled Postgres connections behind.
        """
        pool, self._saver_pool = self._saver_pool, None
        self._saver = None
        if pool is not None:
            await pool.close()

    async def _save_ref(self, graph, config: dict, run_id: str, thread_id: str) -> None:
        try:
            snapshot = await graph.aget_state(config)
        except Exception:
            return
        await self._save_ref_from_snapshot(snapshot, run_id, thread_id)

    async def _save_ref_from_snapshot(
        self, snapshot, run_id: str, thread_id: str,
    ) -> None:
        if snapshot is None:
            return
        configurable = (snapshot.config or {}).get('configurable') or {}
        checkpoint_id = configurable.get('checkpoint_id')
        if not checkpoint_id:
            return
        namespace = configurable.get('checkpoint_ns') or ''
        now = now_ms()
        async with self.database.sessions.begin() as db:
            ref = await db.get(RunCheckpointRef, run_id)
            if ref is None:
                run = await db.get(Run, run_id)
                if run is None:
                    return
                db.add(RunCheckpointRef(
                    organization_id=run.organization_id,
                    run_id=run_id, checkpoint_id=str(checkpoint_id),
                    namespace=str(namespace)[:200], schema_version=1, updated_at=now,
                ))
            else:
                ref.checkpoint_id = str(checkpoint_id)
                ref.namespace = str(namespace)[:200]
                ref.schema_version = 1
                ref.updated_at = now

    # ------------------------------------------------------------------ resume / cancel

    async def resume(
        self, db: AsyncSession, principal: Principal, run_id: str,
        body: WorkflowRunResumeInput,
    ) -> tuple[Run, str | None]:
        run = await self._load_owned_run(db, principal, run_id)
        state = _state(run)
        if body.idempotency_key in state['usedApprovalKeys']:
            # Idempotent replay: the same decision never enqueues a second execution,
            # even when the first one already drove the run to a terminal state.
            return run, None
        if run.status in TERMINAL_RUN_STATUSES:
            raise PlatformError('RUN_NOT_RESUMABLE', '运行已结束，无法恢复', 409)
        ref = await db.get(RunCheckpointRef, run.id)
        if ref is None or ref.schema_version != 1:
            raise PlatformError('RUN_NOT_RESUMABLE', '运行没有可恢复的检查点', 409)
        if run.checkpoint_thread_id and run.checkpoint_thread_id != run.id:
            raise PlatformError('RUN_NOT_RESUMABLE', '检查点线程不一致', 409)

        if run.status == 'WAITING_APPROVAL':
            pending = state.get('pendingApproval') or {}
            if not pending or body.approval_id != pending.get('approvalId'):
                raise PlatformError('RUN_APPROVAL_INVALID', '审批标识不匹配', 409)
            if body.decision is None:
                raise PlatformError('RUN_APPROVAL_INVALID', '缺少审批决定', 400)
            deadline = pending.get('deadlineAt')
            if isinstance(deadline, int) and now_ms() > deadline:
                raise PlatformError('RUN_APPROVAL_EXPIRED', '审批已过期', 409)
            if body.decision == 'APPROVE':
                schema = pending.get('inputSchema') or {}
                if schema:
                    try:
                        jsonschema.validate(body.values or {}, schema)
                    except jsonschema.ValidationError as exc:
                        raise PlatformError(
                            'RUN_APPROVAL_VALUES', f'审批值不合法：{exc.message}', 400,
                        ) from exc
            elif body.values:
                raise PlatformError('RUN_APPROVAL_VALUES', '拒绝时不允许提交审批值', 400)
            state['decision'] = {
                'approvalId': body.approval_id,
                'decision': body.decision,
                'values': body.values or {},
                'idempotencyKey': body.idempotency_key,
            }
        elif run.status != 'INTERRUPTED':
            raise PlatformError('RUN_NOT_RESUMABLE', '当前状态不允许恢复', 409)

        state['usedApprovalKeys'] = [
            *state['usedApprovalKeys'], body.idempotency_key,
        ]
        run.resume_state = json.dumps(state, ensure_ascii=False)
        run.update_time = now_ms()
        job = self._job(principal, run.id, 'resume')
        db.add(job)
        await db.flush()
        return run, job.id

    async def cancel(
        self, db: AsyncSession, principal: Principal, run_id: str,
    ) -> bool:
        run = await self._load_owned_run(db, principal, run_id)
        previous = run.status
        now = now_ms()
        result = await db.execute(update(Run).where(
            Run.id == run.id,
            Run.status.in_(('QUEUED', 'RUNNING', 'WAITING_APPROVAL')),
        ).values(
            status='CANCELLED', error_code='RUN_CANCELLED', error_message='运行已取消',
            finished_at=now, update_time=now,
        ))
        if (result.rowcount or 0) == 0:
            return True
        if previous in ('QUEUED', 'WAITING_APPROVAL'):
            # No executor is driving the run, so this transaction owns the final event.
            seq = int(await db.scalar(select(func.coalesce(
                func.max(RunEventRow.seq), 0,
            )).where(RunEventRow.run_id == run.id)) or 0) + 1
            db.add(RunEventRow(
                run_id=run.id,
                organization_id=run.organization_id,
                principal_id=run.principal_id,
                agent_id=run.agent_id,
                conversation_id=run.conversation_id,
                chat_id=run.id,
                message_id=run.id,
                seq=seq,
                type='run.failed',
                schema_version=1,
                payload=json.dumps({
                    'schemaVersion': 1, 'runId': run.id, 'seq': seq,
                    'eventId': uuid4().hex, 'createdAt': now,
                    'type': 'run.failed', 'data': {'errorCode': 'RUN_CANCELLED'},
                }, ensure_ascii=False),
                create_time=now,
            ))
        return True

    # ------------------------------------------------------------------ reads

    async def run_dto(
        self, db: AsyncSession, principal: Principal, run_id: str,
    ) -> WorkflowRunDTO:
        run = await self._load_run(db, principal, run_id)
        revision = (
            await db.get(WorkflowRevision, run.workflow_revision_id)
            if run.workflow_revision_id else None
        )
        step = int(await db.scalar(select(func.count()).select_from(RunEventRow).where(
            RunEventRow.run_id == run.id,
            RunEventRow.type == 'workflow.node.completed',
        )) or 0)
        ref = await db.get(RunCheckpointRef, run.id)
        return WorkflowRunDTO(
            id=run.id,
            status=run.status,
            workflow_id=revision.workflow_id if revision else None,
            workflow_revision_id=run.workflow_revision_id,
            step=step,
            error_code=run.error_code,
            error_message=run.error_message,
            checkpoint_time=ref.updated_at if ref else None,
            create_time=run.create_time,
            update_time=run.update_time,
        )

    async def events(
        self, db: AsyncSession, principal: Principal, run_id: str,
        after_seq: int, limit: int,
    ) -> WorkflowEventPageDTO:
        run = await self._load_run(db, principal, run_id)
        first = await db.scalar(select(func.min(RunEventRow.seq)).where(
            RunEventRow.run_id == run.id,
        ))
        if first is not None and after_seq + 1 < int(first):
            raise PlatformError(
                'RUN_EVENTS_EXPIRED',
                f'事件已超出保留期，最早可用 seq={int(first)}',
                410,
            )
        rows = list(await db.scalars(select(RunEventRow).where(
            RunEventRow.run_id == run.id,
            RunEventRow.seq > after_seq,
        ).order_by(RunEventRow.seq).limit(limit + 1)))
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = [
            WorkflowRunEventDTO(
                schema_version=row.schema_version or 1,
                run_id=row.run_id,
                seq=row.seq,
                event_id=str(json.loads(row.payload or '{}').get('eventId') or ''),
                created_at=int(json.loads(row.payload or '{}').get('createdAt') or row.create_time),
                type=row.type,
                data=dict(json.loads(row.payload or '{}').get('data') or {}),
            )
            for row in rows
        ]
        return WorkflowEventPageDTO(
            items=items,
            next_after_seq=items[-1].seq if items else after_seq,
            has_more=has_more,
            terminal=run.status in RUN_TERMINAL_STATUSES,
            status=run.status,
        )

    async def stream_events(self, run_id: str, after_seq: int = 0):
        """Poll persisted events until the run reaches a terminal status.

        Only committed rows are replayed, so an SSE consumer can reconnect with
        ``afterSeq`` and never observe an event the database does not have.
        """
        cursor = after_seq
        while True:
            async with self.database.sessions() as db:
                rows = list(await db.scalars(select(RunEventRow).where(
                    RunEventRow.run_id == run_id,
                    RunEventRow.seq > cursor,
                ).order_by(RunEventRow.seq)))
                status = await db.scalar(select(Run.status).where(Run.id == run_id))
            for row in rows:
                cursor = row.seq
                yield _run_event(row)
            if status in RUN_TERMINAL_STATUSES:
                # Terminal event is written after the status UPDATE; one final read
                # closes that small window before ending the stream.
                async with self.database.sessions() as db:
                    rows = list(await db.scalars(select(RunEventRow).where(
                        RunEventRow.run_id == run_id,
                        RunEventRow.seq > cursor,
                    ).order_by(RunEventRow.seq)))
                for row in rows:
                    cursor = row.seq
                    yield _run_event(row)
                return
            await asyncio.sleep(0.2)

    async def _load_run(
        self, db: AsyncSession, principal: Principal, run_id: str,
    ) -> Run:
        run = await db.get(Run, run_id)
        if (
            run is None
            or run.organization_id != principal.organization_id
            or not run.workflow_revision_id
        ):
            raise PlatformError('COMMON_404', '运行不存在', 404)
        if principal.kind == 'USER' and run.principal_id == principal.user_id:
            return run
        revision = await db.get(WorkflowRevision, run.workflow_revision_id)
        workflow = await db.get(Workflow, revision.workflow_id) if revision else None
        if workflow is None:
            raise PlatformError('COMMON_404', '运行不存在', 404)
        try:
            await authorize(db, principal, 'read', ResourceRef('workflow', workflow.id))
        except PlatformError as exc:
            raise PlatformError('COMMON_404', '运行不存在', 404) from exc
        return run

    async def _load_owned_run(
        self, db: AsyncSession, principal: Principal, run_id: str,
    ) -> Run:
        run = await db.get(Run, run_id)
        if (
            run is None
            or run.organization_id != principal.organization_id
            or not run.workflow_revision_id
            or principal.kind != 'USER'
            or run.principal_id != principal.user_id
        ):
            raise PlatformError('COMMON_404', '运行不存在', 404)
        return run


class _RunView:
    """Minimal run projection the event sink needs (it never touches the ORM row)."""

    def __init__(
        self, id: str, organization_id: str, principal_id: str,
        agent_id: str | None, conversation_id: str | None,
    ):
        self.id = id
        self.organization_id = organization_id
        self.principal_id = principal_id
        self.agent_id = agent_id
        self.conversation_id = conversation_id


class RunExecuteHandler:
    """Adapter from the kind registry to :class:`WorkflowRunService`."""

    def __init__(self, service: WorkflowRunService):
        self.service = service

    async def __call__(self, context: JobContext, database) -> JobResult:
        return await self.service.execute_job(context)
