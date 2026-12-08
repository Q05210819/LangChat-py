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

from sqlalchemy import Table, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.entities import (
    Account,
    AccountTrialGrant,
    EmailVerificationToken,
    Organization,
    Session,
    User,
    UserOrganization,
    now_ms,
)
from app.billing.entities import (
    BillingEvent,
    Invoice,
    Payment,
    Subscription,
    UsageEvent,
)
from app.db import Database
from app.files.entities import StoredFile
from app.governance.entities import SecurityEvent
from app.media.entities import MediaTask
from app.memory.entities import ConversationSummary, Memory, MemorySetting
from app.observability.entities import ModelCall
from app.runtime.entities import Conversation, Message, Run, RunEventRow
from app.sandbox.entities import SandboxExecution
from app.settings import Settings
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import DataSubjectRequest
from app.tenancy.export import (
    ALEMBIC_REVISION,
    EXPORT_MEDIA_TYPE,
    SCHEMA_VERSION,
    line,
)
from app.tenancy.pii import redact_row, redacted_columns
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

    memberships = (await db.execute(
        select(UserOrganization.organization_id, UserOrganization.user_id)
        .where(UserOrganization.account_id == account_id)
        .order_by(UserOrganization.organization_id)
    )).all()
    owned = set((await db.execute(
        select(Organization.id).where(Organization.owner_account_id == account_id)
    )).scalars().all())

    for organization_id, user_id in memberships:
        org = Organization.id == organization_id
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
            _Selection(ModelCall.__table__, organization_id, [
                ModelCall.organization_id == organization_id,
                ModelCall.run_id.in_(select(Run.id).where(
                    Run.organization_id == organization_id,
                    Run.principal_id == user_id,
                )),
            ]),
            _Selection(UsageEvent.__table__, organization_id, [
                UsageEvent.organization_id == organization_id,
                UsageEvent.run_id.in_(select(Run.id).where(
                    Run.organization_id == organization_id,
                    Run.principal_id == user_id,
                )),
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
        ])
        if organization_id in owned:
            for table in _BILLING_TABLES:
                selections.append(_Selection(
                    table.__table__, organization_id,
                    [table.organization_id == organization_id],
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


__all__ = [
    'EXPORT_MEDIA_TYPE',
    'account_export_stream',
]