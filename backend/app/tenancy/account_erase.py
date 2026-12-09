"""In-place, unrecoverable account erasure.

Account erasure is deliberately *not* a tenant purge: the organization, its other
members and the append-only lifecycle ledger survive. What disappears is every row the
subject owns or authored, plus the object bytes those rows reference. ``users`` rows are
retained in anonymised form only so foreign keys from surviving rows (for example a
shared knowledge base created by somebody else) stay valid; the global ``accounts`` row is
disabled with a sentinel password that can never verify.

The delete order is FK-safe: ``aigc_workspace_file.oss_id`` has no ``ON DELETE`` action, so
workspace-file references and the bytes themselves are removed before ``aigc_oss`` rows;
run children are deleted explicitly where the FK is ``SET NULL`` (usage events have no FK
at all). An organization the account still owns blocks erasure with
``OWNER_TRANSFER_REQUIRED`` / ``ORGANIZATION_DELETE_REQUIRED`` until ownership is
transferred or the organization is deleted.
"""

from __future__ import annotations

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.a2a.entities import A2APeer
from app.agents.entities import Agent
from app.analysis.entities import (
    BusinessConnector,
    Datasource,
    QueryReview,
    SemanticModel,
)
from app.api.errors import PlatformError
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
from app.billing.entities import UsageEvent
from app.connectors.entities import CustomTool, OpenApiConnector
from app.files.entities import StoredFile
from app.files.factory import create_storage
from app.governance.entities import ContentCheck, Notification, SecurityEvent
from app.knowledge.entities import KnowledgeBase, KnowledgeDocument
from app.media.entities import MediaTask
from app.memory.entities import ConversationSummary, Memory, MemoryEmbedding, MemorySetting
from app.observability.entities import ModelCall
from app.prompts.entities import PromptTemplate
from app.runtime.entities import (
    Conversation,
    Message,
    Run,
    RunCheckpointRef,
    RunEventRow,
)
from app.sandbox.entities import SandboxExecution
from app.settings import Settings
from app.skills.entities import Skill
from app.tenancy.audit import record_lifecycle_event
from app.tenancy.entities import CheckpointThread, DataSubjectRequest
from app.tenancy.purge import delete_saver_rows
from app.workflows.entities import Workflow, WorkflowTemplate
from app.workspace.entities import Workspace, WorkspaceFile


async def _assert_not_owner(db: AsyncSession, account_id: str) -> None:
    owned = (await db.execute(select(Organization.id).where(
        Organization.owner_account_id == account_id,
    ))).scalars().all()
    for organization_id in owned:
        others = await db.scalar(select(func.count()).select_from(UserOrganization).where(
            UserOrganization.organization_id == organization_id,
            UserOrganization.account_id != account_id,
        )) or 0
        if others > 0:
            raise PlatformError(
                'OWNER_TRANSFER_REQUIRED',
                '账户仍是某个组织的所有者且该组织还有其他成员，请先转让所有权',
                409,
            )
        raise PlatformError(
            'ORGANIZATION_DELETE_REQUIRED',
            '账户是某个组织的唯一成员，请先删除该组织',
            409,
        )


async def _delete_object_bytes(
    db: AsyncSession, settings: Settings, user_ids: list[str],
) -> int:
    """Delete workspace-file references first, then the stored bytes and oss rows."""
    files = (await db.execute(select(
        StoredFile.id, StoredFile.object_key, StoredFile.platform,
    ).where(StoredFile.owner_id.in_(user_ids)))).all()
    if not files:
        return 0
    ids = [row[0] for row in files]
    await db.execute(delete(WorkspaceFile).where(WorkspaceFile.oss_id.in_(ids)))
    storage = None
    for _file_id, object_key, platform in files:
        if storage is None:
            storage = create_storage(settings)
        if (platform or 'LOCAL') != storage.platform:
            # Same fail-closed rule as the tenant purge: never orphan bytes in a backend
            # this process cannot reach.
            raise PlatformError(
                'FILE_STORAGE_NOT_CONFIGURED',
                '对象存储后端与记录不一致，无法删除账户对象',
                503,
            )
        storage.delete(object_key)
    await db.execute(delete(StoredFile).where(StoredFile.id.in_(ids)))
    return len(ids)


async def erase_account(
    db: AsyncSession,
    settings: Settings,
    account_id: str,
    *,
    organization_id: str,
    request_id: str | None = None,
    extra_detail: dict | None = None,
) -> dict:
    """Erase one account inside the caller's transaction; returns row counts.

    The caller must have an explicit tenant-bypass session (the operation spans every
    organization the account belongs to) and must commit the transaction itself.
    """
    account = await db.get(Account, account_id)
    if account is None:
        raise PlatformError('COMMON_404', '账户不存在', 404)
    await _assert_not_owner(db, account_id)

    old_email = account.email
    users = (await db.execute(select(User).where(
        User.account_id == account_id,
    ))).scalars().all()
    user_ids = [user.id for user in users]

    counts: dict[str, int] = {}

    def note(name: str, result) -> None:
        counts[name] = result.rowcount or 0

    # 1. Object bytes and the workspace-file rows that point at them.
    counts['objectsDeleted'] = await _delete_object_bytes(db, settings, user_ids)

    # 2. Run-scoped rows whose FK only nulls when the run is removed.
    subject_runs = select(Run.id).where(Run.principal_id.in_(user_ids))
    subject_messages = select(Message.id).where(Message.user_id.in_(user_ids))
    note('contentChecks', await db.execute(delete(ContentCheck).where(
        ContentCheck.run_id.in_(subject_runs)
        | ContentCheck.message_id.in_(subject_messages),
    )))
    note('usageEvents', await db.execute(delete(UsageEvent).where(
        UsageEvent.run_id.in_(subject_runs),
    )))
    note('notifications', await db.execute(delete(Notification).where(
        Notification.recipient_user_id.in_(user_ids),
    )))

    # 3. Runtime content. LangGraph saver rows are keyed only by thread id, and the run
    # row is the last pointer to that mapping, so the saver state and the mapping rows are
    # removed *before* the runs below. ``delete_saver_rows`` is shared with the tenant
    # purge; the caller (this transaction) owns the delete.
    subject_run_rows = (await db.execute(select(
        Run.id, Run.checkpoint_thread_id,
    ).where(Run.principal_id.in_(user_ids)))).all()
    subject_run_ids = [row[0] for row in subject_run_rows]
    thread_ids = {row[1] for row in subject_run_rows if row[1]}
    if subject_run_ids:
        thread_ids.update((await db.execute(select(CheckpointThread.thread_id).where(
            CheckpointThread.run_id.in_(subject_run_ids),
        ))).scalars().all())
    counts['checkpointSaverRows'] = sum(
        (await delete_saver_rows(db, thread_ids)).values(),
    )
    if subject_run_ids:
        note('runCheckpointRefs', await db.execute(delete(RunCheckpointRef).where(
            RunCheckpointRef.run_id.in_(subject_run_ids),
        )))
    if thread_ids:
        note('checkpointThreads', await db.execute(delete(CheckpointThread).where(
            CheckpointThread.thread_id.in_(thread_ids),
        )))
    note('modelCalls', await db.execute(delete(ModelCall).where(
        ModelCall.run_id.in_(subject_runs),
    )))
    note('runEvents', await db.execute(delete(RunEventRow).where(
        RunEventRow.principal_id.in_(user_ids),
    )))
    note('runs', await db.execute(delete(Run).where(Run.principal_id.in_(user_ids))))
    note('sandboxExecutions', await db.execute(delete(SandboxExecution).where(
        SandboxExecution.owner_id.in_(user_ids),
    )))
    note('mediaTasks', await db.execute(delete(MediaTask).where(
        MediaTask.owner_id.in_(user_ids),
    )))
    note('messages', await db.execute(delete(Message).where(
        Message.user_id.in_(user_ids),
    )))
    note('conversationSummaries', await db.execute(delete(ConversationSummary).where(
        ConversationSummary.conversation_id.in_(select(Conversation.id).where(
            Conversation.owner_id.in_(user_ids),
        )),
    )))
    note('workspaceFiles', await db.execute(delete(WorkspaceFile).where(
        WorkspaceFile.workspace_id.in_(select(Workspace.id).where(
            Workspace.owner_id.in_(user_ids),
        )),
    )))
    note('workspaces', await db.execute(delete(Workspace).where(
        Workspace.owner_id.in_(user_ids),
    )))
    note('conversations', await db.execute(delete(Conversation).where(
        Conversation.owner_id.in_(user_ids),
    )))

    # 4. Long-term memory.
    note('memoryEmbeddings', await db.execute(delete(MemoryEmbedding).where(
        MemoryEmbedding.memory_id.in_(select(Memory.id).where(
            Memory.owner_id.in_(user_ids),
        )),
    )))
    note('memories', await db.execute(delete(Memory).where(
        Memory.owner_id.in_(user_ids),
    )))
    note('memorySettings', await db.execute(delete(MemorySetting).where(
        MemorySetting.user_id.in_(user_ids),
    )))

    # 5. Subject-owned knowledge, analysis and agent assets.
    note('knowledgeDocuments', await db.execute(delete(KnowledgeDocument).where(
        KnowledgeDocument.owner_id.in_(user_ids),
    )))
    note('knowledgeBases', await db.execute(delete(KnowledgeBase).where(
        KnowledgeBase.owner_id.in_(user_ids),
    )))
    note('queryReviews', await db.execute(delete(QueryReview).where(
        QueryReview.requester_id.in_(user_ids),
    )))
    note('semanticModels', await db.execute(delete(SemanticModel).where(
        SemanticModel.owner_id.in_(user_ids),
    )))
    note('datasources', await db.execute(delete(Datasource).where(
        Datasource.owner_id.in_(user_ids),
    )))
    note('businessConnectors', await db.execute(delete(BusinessConnector).where(
        BusinessConnector.owner_id.in_(user_ids),
    )))
    note('agents', await db.execute(delete(Agent).where(Agent.owner_id.in_(user_ids))))
    note('promptTemplates', await db.execute(delete(PromptTemplate).where(
        PromptTemplate.owner_id.in_(user_ids),
    )))
    note('skills', await db.execute(delete(Skill).where(Skill.owner_id.in_(user_ids))))
    note('workflows', await db.execute(delete(Workflow).where(
        Workflow.owner_id.in_(user_ids),
    )))
    note('workflowTemplates', await db.execute(delete(WorkflowTemplate).where(
        WorkflowTemplate.owner_id.in_(user_ids),
    )))
    note('openApiConnectors', await db.execute(delete(OpenApiConnector).where(
        OpenApiConnector.owner_id.in_(user_ids),
    )))
    note('customTools', await db.execute(delete(CustomTool).where(
        CustomTool.owner_id.in_(user_ids),
    )))
    note('a2aPeers', await db.execute(delete(A2APeer).where(
        A2APeer.owner_id.in_(user_ids),
    )))

    # 6. Remaining stored files (nested in somebody else's workspace, etc.).
    note('storedFiles', await db.execute(delete(StoredFile).where(
        StoredFile.owner_id.in_(user_ids),
    )))

    # 7. Account-level tokens and memberships. The account row itself is anonymised below.
    if user_ids:
        note('userRoles', await db.execute(delete(UserRole).where(
            UserRole.user_id.in_(user_ids),
        )))
    note('memberships', await db.execute(delete(UserOrganization).where(
        UserOrganization.account_id == account_id,
    )))
    note('sessions', await db.execute(delete(Session).where(
        Session.account_id == account_id,
    )))
    note('emailTokens', await db.execute(delete(EmailVerificationToken).where(
        EmailVerificationToken.account_id == account_id,
    )))
    note('trialGrants', await db.execute(delete(AccountTrialGrant).where(
        AccountTrialGrant.account_id == account_id,
    )))
    invitation_email = OrganizationInvitation.email == old_email
    invitation_actor = (
        OrganizationInvitation.invited_by.in_(user_ids) if user_ids else None
    )
    note('invitations', await db.execute(delete(OrganizationInvitation).where(
        invitation_email
        if invitation_actor is None
        else invitation_email | invitation_actor,
    )))

    # 8. Retention skeleton: scrub content-bearing side channels, keep ids/actions.
    if user_ids:
        await db.execute(update(SecurityEvent).where(
            SecurityEvent.actor.in_(user_ids),
        ).values(actor=None, resource_id=None, run_id=None, metadata_json='{}'))
    await db.execute(update(DataSubjectRequest).where(
        DataSubjectRequest.account_id == account_id,
    ).values(note=None, download_token=None))

    # 9. Anonymise the member rows (kept for FK integrity) and disable the account.
    for user in users:
        user.username = f'deleted-{user.id}'
        user.real_name = None
        user.phone = None
        user.email = None
        user.avatar = None
        user.sex = None
        user.status = 0

    account.email = f'deleted+{account_id}@invalid'
    account.password_hash = '!'
    account.email_verified_at = None
    account.last_login_at = None
    account.failed_attempts = 0
    account.locked_until = now_ms()
    account.status = 0

    detail = {'accountId': account_id}
    if extra_detail:
        detail.update(extra_detail)
    await record_lifecycle_event(
        db, organization_id, 'ACCOUNT_ERASED',
        actor_account_id=account_id,
        request_id=request_id,
        detail=detail,
    )
    await db.flush()
    return counts


__all__ = ['erase_account']