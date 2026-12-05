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

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import delete, func, select, update

from app.api.errors import PlatformDTO, PlatformError, ok, request_id_context
from app.auth.entities import (
    Account,
    EmailVerificationToken,
    Organization,
    OrganizationInvitation,
    Session,
    User,
    UserOrganization,
    now_ms,
)
from app.auth.router import DB, Current
from app.jobs.entities import Job
from app.tenancy.audit import record_lifecycle_event
from app.tenancy.context import tenant_bypass
from app.tenancy.entities import (
    DELETION_MODES,
    LIFECYCLE_ACTIVE,
    LIFECYCLE_DEACTIVATED,
    LIFECYCLE_PENDING_DELETION,
    TenantDeletion,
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


@router.get('/account/export')
async def export_account(request: Request, current: Current):
    account_id = current.principal.account_id
    if not account_id:
        raise PlatformError('COMMON_400', '当前主体没有账户身份', 400)
    with tenant_bypass('account DSAR export'):
        async with request.app.state.database.sessions() as db:
            account = await db.get(Account, account_id)
            if account is None:
                raise PlatformError('COMMON_404', '账户不存在', 404)
            rows = (await db.execute(
                select(UserOrganization.organization_id, Organization.status)
                .join(Organization, Organization.id == UserOrganization.organization_id)
                .where(UserOrganization.account_id == account_id)
            )).all()
    return ok({
        'account': {
            'accountId': account.id,
            'email': account.email,
            'status': account.status,
            'emailVerifiedAt': account.email_verified_at,
            'lastLoginAt': account.last_login_at,
            'createdAt': account.create_time,
        },
        'memberships': [
            {'organizationId': organization_id, 'organizationStatus': status}
            for organization_id, status in rows
        ],
    })


@router.post('/account/erase')
async def erase_account(request: Request, current: Current):
    account_id = current.principal.account_id
    if not account_id:
        raise PlatformError('COMMON_400', '当前主体没有账户身份', 400)
    # Erasure touches the global account row and every organization's ``users`` row for
    # this account, so it runs under an explicit bypass in its own transaction.
    with tenant_bypass('account erasure (in-place anonymisation)'):
        async with request.app.state.database.sessions.begin() as db:
            account = await db.get(Account, account_id)
            if account is None:
                raise PlatformError('COMMON_404', '账户不存在', 404)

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

            old_email = account.email
            users = (await db.execute(select(User).where(
                User.account_id == account_id,
            ))).scalars().all()
            for user in users:
                user.username = f'deleted-{user.id}'
                user.real_name = None
                user.phone = None
                user.email = None
                user.avatar = None

            now = now_ms()
            await db.execute(update(Session).where(
                Session.account_id == account_id,
                Session.revoked_at.is_(None),
            ).values(revoked_at=now))
            await db.execute(delete(OrganizationInvitation).where(
                OrganizationInvitation.email == old_email,
                OrganizationInvitation.accepted_at.is_(None),
            ))
            await db.execute(delete(EmailVerificationToken).where(
                EmailVerificationToken.account_id == account_id,
            ))

            # ``accounts.password_hash`` is NOT NULL; a sentinel that can never verify is
            # the in-place equivalent of clearing it without widening the schema.
            account.email = f'deleted+{account_id}@invalid'
            account.password_hash = '!'
            account.email_verified_at = None
            account.last_login_at = None
            account.failed_attempts = 0
            account.locked_until = now
            account.status = 0

            await record_lifecycle_event(
                db, current.principal.organization_id, 'ACCOUNT_ERASED',
                actor_account_id=account_id,
                request_id=request_id_context.get(None),
                detail={'accountId': account_id},
            )
            await db.flush()
    return ok({'accountId': account_id, 'erased': True})


__all__ = ['router']