"""Tenant lifecycle and data-subject APIs (SaaS Wave 5-B).

Every route here is reachable while the organization is DEACTIVATED or PENDING_DELETION:
the lifecycle gate's allowlist covers ``/api/v1/organizations/`` and ``/api/v1/account/``,
and owner/admin authorization is enforced by the endpoint itself. The billing ``status``
(SUSPENDED) is never consulted here; lifecycle decisions use only ``lifecycle_state`` and
``deleted_at``.

Mutating calls are idempotent on the ``Idempotency-Key`` header (or a body
``idempotencyKey``). A repeated deactivate/reactivate/delete therefore appends at most one
lifecycle event and creates at most one deletion plus one queued purge job.
"""

from __future__ import annotations

import json
import secrets
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import StringConstraints
from sqlalchemy import func, select, update

from app.api.errors import PlatformDTO, PlatformError, ok, request_id_context
from app.auth.entities import (
    Account,
    Organization,
    Role,
    Session,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.router import DB, Current
from app.auth.schemas import Slug
from app.auth.service import token_hash
from app.jobs.entities import Job
from app.tenancy import provisioning
from app.tenancy.account_erase import erase_account
from app.tenancy.account_export import account_export_stream
from app.tenancy.audit import record_lifecycle_event
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import (
    DELETION_MODES,
    DSAR_COMPLETED,
    DSAR_ERASE,
    DSAR_EXPORT,
    DSAR_PENDING,
    DSAR_REJECTED,
    DSAR_TYPES,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_DEACTIVATED,
    LIFECYCLE_PENDING_DELETION,
    DataSubjectRequest,
    TenantDeletion,
    TenantLifecycleEvent,
)
from app.tenancy.export import (
    EXPORT_MEDIA_TYPE,
    count_rows,
    export_stream,
    export_tables,
)
from app.tenancy.purge import cancel_deletion, create_deletion

router = APIRouter(prefix='/api/v1', tags=['tenancy'])

INACTIVE_ERROR = 'ORGANIZATION_INACTIVE'


class LifecycleInput(PlatformDTO):
    reason: str | None = None
    idempotency_key: str | None = None


class DeleteInput(PlatformDTO):
    mode: str
    confirm: str
    reason: str | None = None
    idempotency_key: str | None = None


class DataSubjectRequestInput(PlatformDTO):
    type: str
    note: str | None = None


class TransferOwnershipInput(PlatformDTO):
    target_account_id: str
    reason: str | None = None
    idempotency_key: str | None = None


class CreateOrganizationInput(PlatformDTO):
    # Same fields and slug rules as self-service signup (``SignupInput``); there is no
    # auto-generated slug, matching the existing convention that the client chooses one.
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    slug: Slug


def _key(request: Request, body: LifecycleInput | DeleteInput | None) -> str | None:
    header = (request.headers.get('Idempotency-Key') or '').strip()
    if header:
        return header[:200]
    if body is not None and body.idempotency_key:
        return body.idempotency_key.strip()[:200] or None
    return None


async def _authorize_org(
    db, current, organization_id: str,
) -> Organization:
    principal = current.principal
    if principal.organization_id != organization_id:
        raise PlatformError('COMMON_403', '无权管理该组织', 403)
    organization = await db.get(Organization, organization_id)
    if organization is None:
        raise PlatformError('COMMON_404', '组织不存在', 404)
    is_owner = bool(
        principal.account_id and organization.owner_account_id == principal.account_id,
    )
    is_admin = 'ADMIN' in (current.profile.roles or [])
    if not (is_owner or is_admin):
        raise PlatformError('COMMON_403', '仅组织所有者或管理员可执行该操作', 403)
    return organization


def _org_state(organization: Organization) -> dict:
    return {
        'organizationId': organization.id,
        'slug': organization.slug,
        'lifecycleState': organization.lifecycle_state,
        'deactivatedAt': organization.deactivated_at,
        'deletedAt': organization.deleted_at,
    }


def _deletion_state(deletion: TenantDeletion) -> dict:
    return {
        'deletionId': deletion.id,
        'organizationId': deletion.organization_id,
        'status': deletion.status,
        'mode': deletion.mode,
        'requestedAt': deletion.requested_at,
        'scheduledFor': deletion.scheduled_for,
        'startedAt': deletion.started_at,
        'completedAt': deletion.completed_at,
        'lastError': deletion.last_error,
    }


def _account_id(current) -> str:
    account_id = current.principal.account_id
    if not account_id:
        raise PlatformError('COMMON_400', '当前主体没有账户身份', 400)
    return account_id


def _dsar_state(ticket: DataSubjectRequest) -> dict:
    return {
        'requestId': ticket.id,
        'organizationId': ticket.organization_id,
        'type': ticket.type,
        'status': ticket.status,
        'requestedAt': ticket.requested_at,
        'completedAt': ticket.completed_at,
        'expiresAt': ticket.expires_at,
        'note': ticket.note,
        'downloadAvailable': bool(
            ticket.type == DSAR_EXPORT
            and ticket.status == DSAR_COMPLETED
            and ticket.download_token is not None
            and ticket.expires_at is not None
            and ticket.expires_at > now_ms()
        ),
    }


async def _revoke_sessions(db, organization_id: str) -> None:
    await db.execute(update(Session).where(
        Session.organization_id == organization_id,
        Session.revoked_at.is_(None),
    ).values(revoked_at=now_ms()))


async def _fail_queued_jobs(db, organization_id: str) -> None:
    await db.execute(update(Job).where(
        Job.organization_id == organization_id,
        Job.status == 'queued',
    ).values(status='failed', error=INACTIVE_ERROR))


@router.post('/organizations')
async def create_organization(
    body: CreateOrganizationInput,
    request: Request,
    db: DB,
    current: Current,
):
    """Create a new organization owned by the signed-in account.

    There is no organization-count quota today (no plan metric limits how many
    organizations an account may own); when one is added it must be enforced here rather
    than bypassed. The creator becomes the organization owner and holds its ADMIN role.
    """
    account_id = _account_id(current)
    organization = await provisioning.create_organization_for_account(
        db, request.app.state.settings,
        account_id=account_id, name=body.name, slug=body.slug,
    )
    return ok({
        'id': organization.id,
        'name': organization.name,
        'slug': organization.slug,
        'isCurrent': False,
        'isDefault': False,
    })


@router.post('/organizations/{organization_id}/deactivate')
async def deactivate_organization(
    organization_id: str,
    request: Request,
    db: DB,
    current: Current,
    body: LifecycleInput | None = None,
):
    organization = await _authorize_org(db, current, organization_id)
    if organization.lifecycle_state == LIFECYCLE_DEACTIVATED:
        return ok(_org_state(organization))
    if organization.lifecycle_state != LIFECYCLE_ACTIVE:
        raise PlatformError('COMMON_400', '当前组织状态不可停用', 400)
    organization.lifecycle_state = LIFECYCLE_DEACTIVATED
    organization.deactivated_at = now_ms()
    await _revoke_sessions(db, organization.id)
    await _fail_queued_jobs(db, organization.id)
    await record_lifecycle_event(
        db, organization.id, 'ORGANIZATION_DEACTIVATED',
        actor_account_id=current.principal.account_id,
        request_id=request_id_context.get(None),
        reason=body.reason if body else None,
        idempotency_key=_key(request, body),
    )
    await db.flush()
    return ok(_org_state(organization))


@router.post('/organizations/{organization_id}/reactivate')
async def reactivate_organization(
    organization_id: str,
    request: Request,
    db: DB,
    current: Current,
    body: LifecycleInput | None = None,
):
    organization = await _authorize_org(db, current, organization_id)
    if organization.lifecycle_state == LIFECYCLE_ACTIVE:
        return ok(_org_state(organization))
    if organization.lifecycle_state != LIFECYCLE_DEACTIVATED:
        raise PlatformError(
            'COMMON_400', '仅已停用的组织可重新启用；待删除的组织请先取消删除', 400,
        )
    organization.lifecycle_state = LIFECYCLE_ACTIVE
    organization.deactivated_at = None
    await record_lifecycle_event(
        db, organization.id, 'ORGANIZATION_REACTIVATED',
        actor_account_id=current.principal.account_id,
        request_id=request_id_context.get(None),
        reason=body.reason if body else None,
        idempotency_key=_key(request, body),
    )
    await db.flush()
    return ok(_org_state(organization))


@router.post('/organizations/{organization_id}/delete')
async def delete_organization(
    organization_id: str,
    body: DeleteInput,
    request: Request,
    db: DB,
    current: Current,
):
    settings = request.app.state.settings
    organization = await _authorize_org(db, current, organization_id)
    mode = (body.mode or '').strip().upper()
    if mode not in DELETION_MODES:
        raise PlatformError('COMMON_400', '不支持的删除模式', 400)
    if not organization.slug or body.confirm != organization.slug:
        raise PlatformError('COMMON_400', '确认值必须与组织标识（slug）完全一致', 400)

    # A client-supplied key is stable across retries; otherwise derive one from the
    # request so a duplicate submission in the same millisecond is still deduplicated.
    key = _key(request, body) or f'{organization.id}:{mode}:{now_ms()}'
    deletion, created = await create_deletion(
        db, settings, organization,
        mode=mode,
        actor_account_id=current.principal.account_id,
        idempotency_key=key,
        reason=body.reason,
    )
    if created:
        organization.lifecycle_state = LIFECYCLE_PENDING_DELETION
        organization.deleted_at = now_ms()
        await _revoke_sessions(db, organization.id)
        await record_lifecycle_event(
            db, organization.id, 'ORGANIZATION_DELETION_REQUESTED',
            actor_account_id=current.principal.account_id,
            request_id=request_id_context.get(None),
            reason=body.reason,
            detail={'mode': mode, 'deletionId': deletion.id},
            idempotency_key=key,
        )
        await db.flush()
    return ok(_deletion_state(deletion))


@router.post('/organizations/{organization_id}/delete/cancel')
async def cancel_organization_deletion(
    organization_id: str,
    request: Request,
    db: DB,
    current: Current,
    body: LifecycleInput | None = None,
):
    settings = request.app.state.settings
    organization = await _authorize_org(db, current, organization_id)
    deletion = await cancel_deletion(db, settings, organization.id)
    if deletion is None:
        raise PlatformError('COMMON_404', '没有可取消的删除请求', 404)
    organization.lifecycle_state = LIFECYCLE_ACTIVE
    organization.deleted_at = None
    await record_lifecycle_event(
        db, organization.id, 'ORGANIZATION_DELETION_CANCELED',
        actor_account_id=current.principal.account_id,
        request_id=request_id_context.get(None),
        reason=body.reason if body else None,
        detail={'deletionId': deletion.id},
        idempotency_key=_key(request, body) or f'{deletion.id}:cancel',
    )
    await db.flush()
    return ok({'organization': _org_state(organization), 'deletion': _deletion_state(deletion)})


@router.get('/organizations/{organization_id}/export')
async def export_organization(
    organization_id: str,
    request: Request,
    db: DB,
    current: Current,
):
    organization = await _authorize_org(db, current, organization_id)
    counts = []
    for table in export_tables():
        counts.append({
            'name': table.name,
            'count': await count_rows(db, table, organization.id),
        })
    # Only table names and row counts are audited, never exported content.
    await record_lifecycle_event(
        db, organization.id, 'ORGANIZATION_EXPORTED',
        actor_account_id=current.principal.account_id,
        request_id=request_id_context.get(None),
        detail={'tables': counts},
    )
    await db.flush()
    stream = export_stream(
        request.app.state.settings, request.app.state.database, organization.id,
    )
    return StreamingResponse(stream, media_type=EXPORT_MEDIA_TYPE)


@router.post('/organizations/{organization_id}/transfer-ownership')
async def transfer_organization_ownership(
    organization_id: str,
    body: TransferOwnershipInput,
    request: Request,
    db: DB,
    current: Current,
):
    principal = current.principal
    organization = await _authorize_org(db, current, organization_id)
    if not principal.account_id or organization.owner_account_id != principal.account_id:
        raise PlatformError('COMMON_403', '仅组织所有者可转让所有权', 403)
    if body.target_account_id == principal.account_id:
        raise PlatformError('COMMON_400', '不能将所有权转让给当前所有者', 400)

    target = await db.scalar(select(UserOrganization).where(
        UserOrganization.organization_id == organization_id,
        UserOrganization.account_id == body.target_account_id,
    ))
    if target is None:
        raise PlatformError('COMMON_400', '目标账户不是该组织成员', 400)

    admin_role = await db.scalar(select(Role).where(
        Role.organization_id == organization_id,
        Role.code == 'ADMIN',
    ))
    if admin_role is None:
        admin_role = Role(
            id=uuid4().hex, organization_id=organization_id, name='管理员',
            code='ADMIN', builtin=True, creator='system', updater='system',
        )
        db.add(admin_role)
        await db.flush()
    exists = await db.scalar(select(UserRole).where(
        UserRole.user_id == target.user_id,
        UserRole.role_id == admin_role.id,
    ))
    if exists is None:
        db.add(UserRole(
            organization_id=organization_id,
            user_id=target.user_id,
            role_id=admin_role.id,
        ))

    previous_owner = organization.owner_account_id
    organization.owner_account_id = body.target_account_id
    await record_lifecycle_event(
        db, organization_id, 'ORGANIZATION_OWNERSHIP_TRANSFERRED',
        actor_account_id=principal.account_id,
        request_id=request_id_context.get(None),
        reason=body.reason,
        detail={
            'fromAccountId': previous_owner,
            'toAccountId': body.target_account_id,
        },
        idempotency_key=_key(request, body),
    )
    await db.flush()
    state = _org_state(organization)
    state['ownerAccountId'] = organization.owner_account_id
    return ok(state)


@router.get('/organizations/{organization_id}/audit-events')
@router.get('/organizations/{organization_id}/audit')
async def list_organization_audit_events(
    organization_id: str,
    db: DB,
    current: Current,
    from_ms: int | None = Query(None, alias='from', ge=0),
    to_ms: int | None = Query(None, alias='to', ge=0),
    action: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200, alias='pageSize'),
):
    await _authorize_org(db, current, organization_id)
    conditions = [TenantLifecycleEvent.organization_id == organization_id]
    if from_ms is not None:
        conditions.append(TenantLifecycleEvent.create_time >= from_ms)
    if to_ms is not None:
        # ``to`` is exclusive so adjacent ranges never duplicate the boundary row.
        conditions.append(TenantLifecycleEvent.create_time < to_ms)
    if action:
        conditions.append(TenantLifecycleEvent.action == action)

    total = int(await db.scalar(
        select(func.count()).select_from(TenantLifecycleEvent).where(*conditions),
    ) or 0)
    rows = (await db.execute(
        select(TenantLifecycleEvent)
        .where(*conditions)
        .order_by(
            TenantLifecycleEvent.create_time.desc(),
            TenantLifecycleEvent.id.desc(),
        )
        .limit(page_size)
        .offset((page - 1) * page_size)
    )).scalars().all()
    items = []
    for row in rows:
        try:
            detail = json.loads(row.detail_json or '{}')
        except ValueError:
            detail = {}
        items.append({
            'eventId': row.id,
            'organizationId': row.organization_id,
            'action': row.action,
            'actorAccountId': row.actor_account_id,
            'requestId': row.request_id,
            'reason': row.reason,
            'detail': detail,
            'idempotencyKey': row.idempotency_key,
            'createTime': row.create_time,
        })
    return ok({'items': items, 'total': total, 'page': page, 'pageSize': page_size})


@router.get('/account/export')
async def export_account(request: Request, current: Current):
    """Stream the subject's own personal data as tagged NDJSON (redacted, uncapped)."""
    account_id = _account_id(current)
    settings = request.app.state.settings
    # Fail before the stream starts if the account no longer exists.
    with tenant_bypass('account DSAR export'):
        async with request.app.state.database.sessions() as db:
            if await db.get(Account, account_id) is None:
                raise PlatformError('COMMON_404', '账户不存在', 404)
    stream = account_export_stream(settings, request.app.state.database, account_id)
    return StreamingResponse(stream, media_type=EXPORT_MEDIA_TYPE)


@router.post('/account/erase')
async def erase_own_account(request: Request, current: Current):
    account_id = _account_id(current)
    # Erasure touches rows in every organization the account belongs to, so it runs under
    # an explicit bypass in its own transaction.
    with tenant_bypass('account erasure (in-place anonymisation)'):
        async with request.app.state.database.sessions.begin() as db:
            await erase_account(
                db, request.app.state.settings, account_id,
                organization_id=current.principal.organization_id,
                request_id=request_id_context.get(None),
            )
    return ok({'accountId': account_id, 'erased': True})


@router.post('/account/requests')
async def submit_data_subject_request(
    body: DataSubjectRequestInput,
    request: Request,
    db: DB,
    current: Current,
):
    account_id = _account_id(current)
    request_type = (body.type or '').strip().lower()
    if request_type not in DSAR_TYPES:
        raise PlatformError('COMMON_400', '请求类型仅支持 export 或 erase', 400)
    ticket = DataSubjectRequest(
        organization_id=current.principal.organization_id,
        account_id=account_id,
        type=request_type,
        status=DSAR_PENDING,
        requested_at=now_ms(),
        note=body.note,
    )
    db.add(ticket)
    await db.flush()
    # Ticket metadata only; the note may contain personal data and is never audited.
    await record_lifecycle_event(
        db, ticket.organization_id, 'ACCOUNT_DSAR_REQUESTED',
        actor_account_id=account_id,
        request_id=request_id_context.get(None),
        detail={'requestId': ticket.id, 'type': request_type},
    )
    await db.flush()
    return ok(_dsar_state(ticket))


@router.get('/account/requests/{request_id}')
async def get_data_subject_request(request_id: str, request: Request, current: Current):
    account_id = _account_id(current)
    with tenant_bypass('account DSAR status'):
        async with request.app.state.database.sessions() as db:
            ticket = await db.get(DataSubjectRequest, request_id)
            if ticket is None or ticket.account_id != account_id:
                raise PlatformError('COMMON_404', '数据主体请求不存在', 404)
            await db.refresh(ticket)
            return ok(_dsar_state(ticket))


@router.post('/account/requests/{request_id}/process')
async def process_data_subject_request(
    request_id: str, request: Request, current: Current,
):
    account_id = _account_id(current)
    settings = request.app.state.settings
    raw_token: str | None = None
    blocked: PlatformError | None = None
    with tenant_bypass('account DSAR processing'):
        async with request.app.state.database.sessions.begin() as db:
            # Lock the ticket so two concurrent process calls cannot both run an erase.
            ticket = await db.get(
                DataSubjectRequest, request_id, with_for_update=True,
            )
            if ticket is None or ticket.account_id != account_id:
                raise PlatformError('COMMON_404', '数据主体请求不存在', 404)
            if ticket.status == DSAR_COMPLETED:
                raise PlatformError('DSAR_ALREADY_COMPLETED', '该请求已完成', 409)
            if ticket.status == DSAR_REJECTED:
                raise PlatformError('DSAR_REJECTED', '该请求已被拒绝', 409)

            if ticket.type == DSAR_EXPORT:
                raw_token = secrets.token_urlsafe(32)
                ticket.status = DSAR_COMPLETED
                ticket.completed_at = now_ms()
                ticket.expires_at = now_ms() + settings.dsar_download_ttl_seconds * 1000
                # Only the SHA-256 hash is stored; the raw token is returned exactly once.
                ticket.download_token = token_hash(raw_token)
                ticket.note = None
                await record_lifecycle_event(
                    db, ticket.organization_id, 'ACCOUNT_DSAR_COMPLETED',
                    actor_account_id=account_id,
                    request_id=request_id_context.get(None),
                    detail={'requestId': ticket.id, 'type': DSAR_EXPORT},
                )
            elif ticket.type == DSAR_ERASE:
                try:
                    await erase_account(
                        db, settings, account_id,
                        organization_id=ticket.organization_id,
                        request_id=request_id_context.get(None),
                        extra_detail={'requestId': ticket.id},
                    )
                except PlatformError as exc:
                    # Only the ownership preconditions fail before any row is touched; a
                    # later failure must roll the whole erase back and stay pending.
                    if exc.code not in {
                        'OWNER_TRANSFER_REQUIRED', 'ORGANIZATION_DELETE_REQUIRED',
                        'COMMON_404',
                    }:
                        raise
                    blocked = exc
                    ticket.status = DSAR_REJECTED
                    ticket.completed_at = now_ms()
                    ticket.note = exc.message
                else:
                    ticket.status = DSAR_COMPLETED
                    ticket.completed_at = now_ms()
                    ticket.note = None
                    await record_lifecycle_event(
                        db, ticket.organization_id, 'ACCOUNT_DSAR_COMPLETED',
                        actor_account_id=account_id,
                        request_id=request_id_context.get(None),
                        detail={'requestId': ticket.id, 'type': DSAR_ERASE},
                    )
            else:  # pragma: no cover - guarded at intake
                raise PlatformError('COMMON_400', '不支持的请求类型', 400)
            await db.flush()
            state = _dsar_state(ticket)
    if blocked is not None:
        raise blocked
    if raw_token is not None:
        state['downloadToken'] = raw_token
    return ok(state)


@router.get('/account/requests/{request_id}/download')
async def download_data_subject_request(
    request_id: str, request: Request, current: Current,
    token: str = Query(..., min_length=1),
):
    account_id = _account_id(current)
    supplied_hash = token_hash(token)
    with tenant_bypass('account DSAR download'):
        async with request.app.state.database.sessions.begin() as db:
            # Lock the row before consuming the token; a second concurrent request then
            # observes ``download_token IS NULL`` instead of downloading a second copy.
            ticket = await db.get(
                DataSubjectRequest, request_id, with_for_update=True,
            )
            if (
                ticket is None
                or ticket.account_id != account_id
                or ticket.type != DSAR_EXPORT
            ):
                raise PlatformError('COMMON_404', '数据主体请求不存在', 404)
            if ticket.status != DSAR_COMPLETED or ticket.download_token is None:
                raise PlatformError('DSAR_TOKEN_INVALID', '下载令牌无效或已被使用', 403)
            if ticket.expires_at is None or ticket.expires_at <= now_ms():
                raise PlatformError('DSAR_TOKEN_EXPIRED', '下载令牌已过期', 410)
            if not secrets.compare_digest(ticket.download_token, supplied_hash):
                raise PlatformError('DSAR_TOKEN_INVALID', '下载令牌无效', 403)
            # One-time: consume before streaming. A mid-stream failure burns the token and
            # the subject can submit a new export request.
            ticket.download_token = None
            await record_lifecycle_event(
                db, ticket.organization_id, 'ACCOUNT_DSAR_DOWNLOADED',
                actor_account_id=account_id,
                request_id=request_id_context.get(None),
                detail={'requestId': ticket.id},
            )
            await db.flush()
    stream = account_export_stream(
        request.app.state.settings, request.app.state.database, account_id,
    )
    return StreamingResponse(stream, media_type=EXPORT_MEDIA_TYPE)


__all__ = ['router']