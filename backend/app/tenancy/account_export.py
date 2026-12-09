"""Streaming account-level DSAR export.

Unlike the organization export (which selects every row of one tenant), an account export
is assembled from rows the subject *owns* inside each organization they belong to. Table
projections are explicit, so adding a new tenant table never silently widens the bundle;
the selectors below are the reviewed list of personal-data tables.

Everything is read under an explicit ``tenant_bypass`` because the bundle spans every
organization the account is a member of. Rows are still filtered by ``account_id`` or by
a per-organization ``user_id`` resolved from ``users.account_id``. Billing rows are
organization-scoped with no per-user attribution, so they are included only for
organizations the account owns. The stream uses the same tagged NDJSON format as
:mod:`app.tenancy.export` and is never capped: pagination exists only to bound memory.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlalchemy import Table, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.entities import A2APeer
from app.agents.entities import Agent, AgentApiKey, AgentRevision
from app.analysis.entities import (
    BusinessConnector,
    Datasource,
    QueryReview,
    SemanticModel,
    SemanticModelRevision,
)
from app.auth.entities import (
    Account,
    AccountTrialGrant,
    EmailVerificationToken,
    Organization,
    OrganizationInvitation,
    Session,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.billing.entities import (
    BillingEvent,
    Invoice,
    Payment,
    Subscription,
    UsageEvent,
)
from app.connectors.entities import (
    CustomTool,
    OpenApiConnector,
    OpenApiOperation,
)
from app.db import Database
from app.files.entities import StoredFile
from app.governance.entities import ContentCheck, Notification, SecurityEvent
from app.knowledge.entities import KnowledgeBase, KnowledgeDocument
from app.mcp.entities import McpServer
from app.media.entities import MediaTask
from app.memory.entities import (
    ConversationSummary,
    Memory,
    MemoryEmbedding,
    MemorySetting,
)
from app.observability.entities import ModelCall
from app.prompts.entities import PromptTemplate, PromptTemplateRevision
from app.runtime.entities import (
    Conversation,
    Message,
    Run,
    RunCheckpointRef,
    RunEventRow,
)
from app.sandbox.entities import SandboxExecution
from app.settings import Settings
from app.skills.entities import Skill, SkillVersion
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import CheckpointThread, DataSubjectRequest
from app.tenancy.export import (
    ALEMBIC_REVISION,
    EXPORT_MEDIA_TYPE,
    SCHEMA_VERSION,
    line,
)
from app.tenancy.pii import redact_row, redacted_columns
from app.workflows.entities import (
    Workflow,
    WorkflowRevision,
    WorkflowTemplate,
    WorkflowTemplateRevision,
)
from app.workspace.entities import Workspace, WorkspaceFile

# Organization-scoped billing rows carry no user attribution. They are exported only for
# organizations the account owns; this is the documented boundary of the bundle.
_BILLING_TABLES = (Subscription, Invoice, Payment, BillingEvent)


@dataclass
class _Selection:
    table: Table
    organization_id: str | None
    where: list


async def _selectors(db: AsyncSession, account_id: str) -> list[_Selection]:
    selections: list[_Selection] = [
        _Selection(Account.__table__, None, [Account.id == account_id]),
        _Selection(UserOrganization.__table__, None,
                   [UserOrganization.account_id == account_id]),
        _Selection(User.__table__, None, [User.account_id == account_id]),
        _Selection(Session.__table__, None, [Session.account_id == account_id]),
        _Selection(EmailVerificationToken.__table__, None,
                   [EmailVerificationToken.account_id == account_id]),
        _Selection(AccountTrialGrant.__table__, None,
                   [AccountTrialGrant.account_id == account_id]),
        _Selection(DataSubjectRequest.__table__, None,
                   [DataSubjectRequest.account_id == account_id]),
    ]

    account = await db.get(Account, account_id)
    memberships = (await db.execute(
        select(UserOrganization.organization_id, UserOrganization.user_id)
        .where(UserOrganization.account_id == account_id)
        .order_by(UserOrganization.organization_id)
    )).all()
    owned = set((await db.execute(
        select(Organization.id).where(Organization.owner_account_id == account_id)
    )).scalars().all())
    member_user_ids: set[str] = set()

    for organization_id, user_id in memberships:
        member_user_ids.add(user_id)
        org = Organization.id == organization_id
        subject_runs = select(Run.id).where(
            Run.organization_id == organization_id,
            Run.principal_id == user_id,
        )
        subject_messages = select(Message.id).where(
            Message.organization_id == organization_id,
            Message.user_id == user_id,
        )
        subject_memories = select(Memory.id).where(
            Memory.organization_id == organization_id,
            Memory.owner_id == user_id,
        )
        selections.append(_Selection(
            Organization.__table__, organization_id, [org],
        ))
        selections.extend([
            _Selection(Conversation.__table__, organization_id, [
                Conversation.organization_id == organization_id,
                Conversation.owner_id == user_id,
            ]),
            _Selection(Message.__table__, organization_id, [
                Message.organization_id == organization_id,
                Message.user_id == user_id,
            ]),
            _Selection(Memory.__table__, organization_id, [
                Memory.organization_id == organization_id,
                Memory.owner_id == user_id,
            ]),
            _Selection(ConversationSummary.__table__, organization_id, [
                ConversationSummary.organization_id == organization_id,
                ConversationSummary.conversation_id.in_(select(Conversation.id).where(
                    Conversation.organization_id == organization_id,
                    Conversation.owner_id == user_id,
                )),
            ]),
            _Selection(MemoryEmbedding.__table__, organization_id, [
                MemoryEmbedding.organization_id == organization_id,
                MemoryEmbedding.memory_id.in_(subject_memories),
            ]),
            _Selection(MemorySetting.__table__, organization_id, [
                MemorySetting.organization_id == organization_id,
                MemorySetting.user_id == user_id,
            ]),
            _Selection(StoredFile.__table__, organization_id, [
                StoredFile.organization_id == organization_id,
                StoredFile.owner_id == user_id,
            ]),
            _Selection(Workspace.__table__, organization_id, [
                Workspace.organization_id == organization_id,
                Workspace.owner_id == user_id,
            ]),
            _Selection(WorkspaceFile.__table__, organization_id, [
                WorkspaceFile.organization_id == organization_id,
                WorkspaceFile.workspace_id.in_(select(Workspace.id).where(
                    Workspace.organization_id == organization_id,
                    Workspace.owner_id == user_id,
                )),
            ]),
            _Selection(Run.__table__, organization_id, [
                Run.organization_id == organization_id,
                Run.principal_id == user_id,
            ]),
            _Selection(RunEventRow.__table__, organization_id, [
                RunEventRow.organization_id == organization_id,
                RunEventRow.principal_id == user_id,
            ]),
            # Run-scoped saver mappings are infrastructure, but they are deleted by
            # account erasure and carry the subject's run identifiers, so the bundle
            # includes them (the LangGraph blob tables themselves are not ORM tables).
            _Selection(CheckpointThread.__table__, organization_id, [
                CheckpointThread.organization_id == organization_id,
                CheckpointThread.run_id.in_(subject_runs),
            ]),
            _Selection(RunCheckpointRef.__table__, organization_id, [
                RunCheckpointRef.organization_id == organization_id,
                RunCheckpointRef.run_id.in_(subject_runs),
            ]),
            _Selection(ModelCall.__table__, organization_id, [
                ModelCall.organization_id == organization_id,
                ModelCall.run_id.in_(subject_runs),
            ]),
            _Selection(UsageEvent.__table__, organization_id, [
                UsageEvent.organization_id == organization_id,
                UsageEvent.run_id.in_(subject_runs),
            ]),
            _Selection(ContentCheck.__table__, organization_id, [
                ContentCheck.organization_id == organization_id,
                ContentCheck.run_id.in_(subject_runs)
                | ContentCheck.message_id.in_(subject_messages),
            ]),
            _Selection(Notification.__table__, organization_id, [
                Notification.organization_id == organization_id,
                Notification.recipient_user_id == user_id,
            ]),
            _Selection(SecurityEvent.__table__, organization_id, [
                SecurityEvent.organization_id == organization_id,
                SecurityEvent.actor == user_id,
            ]),
            _Selection(SandboxExecution.__table__, organization_id, [
                SandboxExecution.organization_id == organization_id,
                SandboxExecution.owner_id == user_id,
            ]),
            _Selection(MediaTask.__table__, organization_id, [
                MediaTask.organization_id == organization_id,
                MediaTask.owner_id == user_id,
            ]),
            # Subject-owned knowledge, analysis, agent and connector assets. Children are
            # selected through their parent's id so only rows the subject owns are read.
            _Selection(KnowledgeBase.__table__, organization_id, [
                KnowledgeBase.organization_id == organization_id,
                KnowledgeBase.owner_id == user_id,
            ]),
            _Selection(KnowledgeDocument.__table__, organization_id, [
                KnowledgeDocument.organization_id == organization_id,
                KnowledgeDocument.owner_id == user_id,
            ]),
            _Selection(Agent.__table__, organization_id, [
                Agent.organization_id == organization_id,
                Agent.owner_id == user_id,
            ]),
            _Selection(AgentRevision.__table__, organization_id, [
                AgentRevision.organization_id == organization_id,
                AgentRevision.agent_id.in_(select(Agent.id).where(
                    Agent.organization_id == organization_id,
                    Agent.owner_id == user_id,
                )),
            ]),
            _Selection(AgentApiKey.__table__, organization_id, [
                AgentApiKey.organization_id == organization_id,
                AgentApiKey.agent_id.in_(select(Agent.id).where(
                    Agent.organization_id == organization_id,
                    Agent.owner_id == user_id,
                )),
            ]),
            _Selection(Skill.__table__, organization_id, [
                Skill.organization_id == organization_id,
                Skill.owner_id == user_id,
            ]),
            _Selection(SkillVersion.__table__, organization_id, [
                SkillVersion.organization_id == organization_id,
                SkillVersion.skill_id.in_(select(Skill.id).where(
                    Skill.organization_id == organization_id,
                    Skill.owner_id == user_id,
                )),
            ]),
            _Selection(Workflow.__table__, organization_id, [
                Workflow.organization_id == organization_id,
                Workflow.owner_id == user_id,
            ]),
            _Selection(WorkflowRevision.__table__, organization_id, [
                WorkflowRevision.organization_id == organization_id,
                WorkflowRevision.workflow_id.in_(select(Workflow.id).where(
                    Workflow.organization_id == organization_id,
                    Workflow.owner_id == user_id,
                )),
            ]),
            _Selection(WorkflowTemplate.__table__, organization_id, [
                WorkflowTemplate.organization_id == organization_id,
                WorkflowTemplate.owner_id == user_id,
            ]),
            _Selection(WorkflowTemplateRevision.__table__, organization_id, [
                WorkflowTemplateRevision.organization_id == organization_id,
                WorkflowTemplateRevision.template_id.in_(select(WorkflowTemplate.id).where(
                    WorkflowTemplate.organization_id == organization_id,
                    WorkflowTemplate.owner_id == user_id,
                )),
            ]),
            _Selection(PromptTemplate.__table__, organization_id, [
                PromptTemplate.organization_id == organization_id,
                PromptTemplate.owner_id == user_id,
            ]),
            _Selection(PromptTemplateRevision.__table__, organization_id, [
                PromptTemplateRevision.organization_id == organization_id,
                PromptTemplateRevision.template_id.in_(select(PromptTemplate.id).where(
                    PromptTemplate.organization_id == organization_id,
                    PromptTemplate.owner_id == user_id,
                )),
            ]),
            _Selection(Datasource.__table__, organization_id, [
                Datasource.organization_id == organization_id,
                Datasource.owner_id == user_id,
            ]),
            _Selection(SemanticModel.__table__, organization_id, [
                SemanticModel.organization_id == organization_id,
                SemanticModel.owner_id == user_id,
            ]),
            _Selection(SemanticModelRevision.__table__, organization_id, [
                SemanticModelRevision.organization_id == organization_id,
                SemanticModelRevision.semantic_model_id.in_(select(
                    SemanticModel.id,
                ).where(
                    SemanticModel.organization_id == organization_id,
                    SemanticModel.owner_id == user_id,
                )),
            ]),
            _Selection(QueryReview.__table__, organization_id, [
                QueryReview.organization_id == organization_id,
                QueryReview.requester_id == user_id,
            ]),
            _Selection(BusinessConnector.__table__, organization_id, [
                BusinessConnector.organization_id == organization_id,
                BusinessConnector.owner_id == user_id,
            ]),
            _Selection(OpenApiConnector.__table__, organization_id, [
                OpenApiConnector.organization_id == organization_id,
                OpenApiConnector.owner_id == user_id,
            ]),
            _Selection(OpenApiOperation.__table__, organization_id, [
                OpenApiOperation.organization_id == organization_id,
                OpenApiOperation.connector_id.in_(select(OpenApiConnector.id).where(
                    OpenApiConnector.organization_id == organization_id,
                    OpenApiConnector.owner_id == user_id,
                )),
            ]),
            _Selection(CustomTool.__table__, organization_id, [
                CustomTool.organization_id == organization_id,
                CustomTool.owner_id == user_id,
            ]),
            _Selection(A2APeer.__table__, organization_id, [
                A2APeer.organization_id == organization_id,
                A2APeer.owner_id == user_id,
            ]),
            # MCP servers have no owner column; authorship is the only attribution, and
            # the credential-bearing columns are redacted by the PII map.
            _Selection(McpServer.__table__, organization_id, [
                McpServer.organization_id == organization_id,
                McpServer.creator == user_id,
            ]),
            _Selection(UserRole.__table__, organization_id, [
                UserRole.organization_id == organization_id,
                UserRole.user_id == user_id,
            ]),
        ])
        if organization_id in owned:
            for table in _BILLING_TABLES:
                selections.append(_Selection(
                    table.__table__, organization_id,
                    [table.organization_id == organization_id],
                ))

    # Invitations are erased by recipient address or by the subject as inviter, in any
    # organization, so the bundle mirrors both predicates in one selection.
    invitation_conditions = []
    if account is not None and account.email:
        invitation_conditions.append(OrganizationInvitation.email == account.email)
    if member_user_ids:
        invitation_conditions.append(
            OrganizationInvitation.invited_by.in_(sorted(member_user_ids)),
        )
    if invitation_conditions:
        selections.append(_Selection(
            OrganizationInvitation.__table__, None, [or_(*invitation_conditions)],
        ))
    return selections


async def _count(db: AsyncSession, selection: _Selection) -> int:
    return int(await db.scalar(
        select(func.count()).select_from(selection.table).where(*selection.where),
    ) or 0)


async def _iter_selection(
    db: AsyncSession, selection: _Selection, *, chunk_rows: int,
) -> AsyncIterator[dict]:
    order = [column for column in selection.table.primary_key.columns]
    offset = 0
    while True:
        statement = select(selection.table).where(*selection.where).limit(
            chunk_rows,
        ).offset(offset)
        if order:
            statement = statement.order_by(*order)
        rows = (await db.execute(statement)).all()
        if not rows:
            return
        for row in rows:
            yield redact_row(selection.table.name, dict(row._mapping))
        if len(rows) < chunk_rows:
            return
        offset += len(rows)


async def account_export_stream(
    settings: Settings,
    database: Database,
    account_id: str,
) -> AsyncIterator[str]:
    """Stream a manifest followed by every personal row owned by ``account_id``."""
    chunk_rows = settings.dsar_export_chunk_rows
    # The bypass lives inside the generator: Starlette may start consuming a streaming
    # response after the route function has already returned and restored its own context.
    with tenant_bypass('account DSAR export stream'):
        async with database.sessions() as db:
            selections = await _selectors(db, account_id)
            counts = []
            for selection in selections:
                counts.append({
                    'name': selection.table.name,
                    'organizationId': selection.organization_id,
                    'count': await _count(db, selection),
                })
            yield line({
                'type': 'manifest',
                'scope': 'account',
                'schemaVersion': SCHEMA_VERSION,
                'accountId': account_id,
                'generatedAt': now_ms(),
                'alembicRevision': ALEMBIC_REVISION,
                'tables': counts,
                'redactedColumns': redacted_columns(),
            })
            for selection in selections:
                async for row in _iter_selection(db, selection, chunk_rows=chunk_rows):
                    yield line({
                        'type': 'table',
                        'table': selection.table.name,
                        'organizationId': selection.organization_id,
                        'row': row,
                    })


async def account_export_table_names(
    db: AsyncSession, account_id: str,
) -> set[str]:
    """Return the set of table names the account bundle selects.

    Exposed so the erase/export parity test can compare the export coverage against the
    tables account erasure deletes instead of asserting a hand-maintained list.
    """
    return {selection.table.name for selection in await _selectors(db, account_id)}


__all__ = [
    'EXPORT_MEDIA_TYPE',
    'account_export_stream',
    'account_export_table_names',
]