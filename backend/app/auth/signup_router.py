"""Self-service signup, email verification and organization invitations (SaaS Wave 1-G).

These are *additive* ``/api/v1/auth`` endpoints; none of the pre-existing routes change
semantics. Signup is protected by Turnstile, a Redis rate limit and a disposable-email
blacklist, and delegates all writes to :mod:`app.tenancy.provisioning` so the account /
organization / owner graph is created atomically.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from sqlalchemy import select

from app.api.errors import PlatformError, ok
from app.auth.entities import (
    Account,
    EmailVerificationToken,
    OrganizationInvitation,
    Role,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.policy import require_permission
from app.auth.router import DB, Current
from app.auth.schemas import (
    CheckSlugDTO,
    InvitationAcceptInput,
    InvitationCreateInput,
    ResendVerificationInput,
    SignupInput,
    SignupResultDTO,
    VerifyEmailInput,
)
from app.auth.service import hash_password, token_hash
from app.billing import entitlements
from app.billing.entities import METRIC_SEAT
from app.features.gate import deployment_feature_enabled, ensure_feature
from app.tenancy import provisioning
from app.tenancy.context import tenant_bypass

router = APIRouter(prefix='/api/v1/auth', tags=['identity'])


def _email_domain(email: str) -> str:
    return email.rsplit('@', 1)[-1].strip().lower()


async def _send_verification(request: Request, to: str, raw_token: str, *, resend: bool = False):
    settings = request.app.state.settings
    url = provisioning.verification_url(settings, raw_token)
    subject = '请验证您的 LangChat 邮箱' if not resend else '重新发送：请验证您的 LangChat 邮箱'
    body = f'请点击以下链接完成邮箱验证：\n{url}\n\n如非本人操作请忽略此邮件。'
    await request.app.state.mailer.send(
        _mail_message(to, subject, body),
    )


def _mail_message(to: str, subject: str, body: str):
    from app.mailer import MailMessage

    return MailMessage(to=to, subject=subject, body=body)


@router.post('/signup')
async def signup(body: SignupInput, request: Request, db: DB):
    settings = request.app.state.settings
    # Signup runs before any organization exists, so only the deployment-wide decision
    # (operator hard-disable + default) applies; the per-organization plan/override is
    # irrelevant here.
    if not settings.signup_enabled or not deployment_feature_enabled('signup'):
        raise PlatformError('SIGNUP_DISABLED', '当前未开放自助注册', 403)

    client_ip = request.client.host if request.client else None

    # Turnstile first: reject obvious bots before touching the database or rate counters.
    verdict = await request.app.state.turnstile.verify(body.turnstile_token, client_ip)
    if not verdict.success:
        raise PlatformError('SIGNUP_TURNSTILE_FAILED', '人机校验未通过，请刷新后重试', 400)

    limiter = request.app.state.rate_limiter
    if not await limiter.hit(
        f'signup:ip:{client_ip or "unknown"}', settings.signup_rate_limit,
        settings.signup_rate_window_seconds, enabled=settings.rate_limit_enabled,
    ):
        raise PlatformError('SIGNUP_RATE_LIMITED', '注册过于频繁，请稍后再试', 429)

    if _email_domain(body.email) in {
        domain.strip().lower() for domain in settings.disposable_email_domains
    }:
        raise PlatformError('SIGNUP_DISPOSABLE_EMAIL', '不支持使用临时邮箱注册', 400)

    result = await provisioning.provision_account_organization(
        db, settings,
        email=body.email, password=body.password.get_secret_value(),
        org_name=body.org_name, slug=body.slug,
    )
    await _send_verification(request, body.email, result.verification_token)
    return ok(SignupResultDTO(
        email=body.email.strip().lower(),
        organization_slug=result.organization.slug,
    ))


@router.post('/signup/verify')
async def verify_email(body: VerifyEmailInput, request: Request, db: DB):
    settings = request.app.state.settings
    client_ip = request.client.host if request.client else 'unknown'
    if not await request.app.state.rate_limiter.hit(
        f'signup:verify:ip:{client_ip}', settings.signup_rate_limit,
        settings.signup_rate_window_seconds, enabled=settings.rate_limit_enabled,
    ):
        raise PlatformError('SIGNUP_RATE_LIMITED', '验证过于频繁，请稍后再试', 429)
    hashed = token_hash(body.token)
    token_row = await db.scalar(select(EmailVerificationToken).where(
        EmailVerificationToken.token_hash == hashed,
    ).limit(1))
    now = now_ms()
    if token_row is None or token_row.consumed_at is not None or token_row.expires_at < now:
        raise PlatformError('SIGNUP_INVALID_TOKEN', '验证链接无效或已过期', 400)
    token_row.consumed_at = now
    account = await db.get(Account, token_row.account_id)
    if account is not None:
        account.email_verified_at = now
    return ok(True)


@router.post('/signup/resend')
async def resend_verification(body: ResendVerificationInput, request: Request, db: DB):
    settings = request.app.state.settings
    client_ip = request.client.host if request.client else 'unknown'
    if not await request.app.state.rate_limiter.hit(
        f'signup:resend:ip:{client_ip}', settings.signup_rate_limit,
        settings.signup_rate_window_seconds, enabled=settings.rate_limit_enabled,
    ):
        raise PlatformError('SIGNUP_RATE_LIMITED', '重发过于频繁，请稍后再试', 429)
    email = body.email.strip().lower()
    # Always answer success to avoid disclosing whether an address is registered.
    account = await db.scalar(select(Account).where(Account.email == email).limit(1))
    if account is not None and account.email_verified_at is None:
        raw_token = await provisioning.issue_verification_token(db, account, email, settings)
        await _send_verification(request, email, raw_token, resend=True)
    return ok(True)


@router.get('/signup/check-slug')
async def check_slug(slug: str, db: DB):
    normalized = slug.strip().lower()
    settings_available = (
        len(normalized) >= 3 and len(normalized) <= 40
        and all(ch.isalnum() or ch == '-' for ch in normalized)
        and normalized[0].isalnum() and normalized[-1].isalnum()
    )
    available = settings_available and await provisioning.check_slug_available(db, normalized)
    return ok(CheckSlugDTO(slug=normalized, available=available))


@router.post('/invitations')
async def create_invitation(body: InvitationCreateInput, request: Request, db: DB, current: Current):
    require_permission(current.principal, 'langchat:user:list')
    settings = request.app.state.settings
    organization_id = current.principal.organization_id
    email = body.email.strip().lower()

    # Invitations are a plan/override-controlled feature for the inviting organization.
    await ensure_feature(db, organization_id, 'invitations')

    members, pending = await provisioning.organization_seat_usage(db, organization_id)
    await entitlements.status_gate(db, organization_id)
    if settings.seats_per_organization and members + pending >= settings.seats_per_organization:
        # Pending invitations already occupy seats, so a new invite only fits below the cap.
        raise PlatformError('ORG_SEATS_EXCEEDED', '已达到席位上限，无法继续邀请', 409)
    # The plan seat quota sits on top of the deployment-wide hard cap; pending
    # invitations already occupy a seat, so the live count supplies the used value.
    await entitlements.check_available(
        db, organization_id, METRIC_SEAT, 1, used_override=members + pending,
    )

    # The invited role must already exist in this organization.
    role = await db.scalar(select(Role).where(
        Role.organization_id == organization_id, Role.code == body.role_code,
    ).limit(1))
    if role is None:
        raise PlatformError('INVITE_UNKNOWN_ROLE', '目标角色不存在', 400)

    raw_token, hashed = provisioning.generate_token()
    invitation = OrganizationInvitation(
        organization_id=organization_id, email=email, role_code=body.role_code,
        token_hash=hashed, invited_by=current.principal.subject_id,
        expires_at=now_ms() + settings.invitation_ttl_seconds * 1000, status='PENDING',
    )
    db.add(invitation)
    await db.flush()

    url = provisioning.invitation_url(settings, raw_token)
    await request.app.state.mailer.send(_mail_message(
        email, '邀请您加入 LangChat 组织',
        f'您被邀请加入组织，请点击链接接受邀请：\n{url}\n',
    ))
    return ok({'email': email, 'roleCode': body.role_code, 'status': 'PENDING'})


def _unique_username(email: str, existing: bool) -> str:
    base = email[:100]
    if not existing:
        return base
    import uuid

    return f'{base[:80]}-{uuid.uuid4().hex[:8]}'


@router.post('/invitations/accept')
async def accept_invitation(body: InvitationAcceptInput, request: Request, db: DB):
    # Unauthenticated: the invitation token resolves the tenant, so there is no request
    # context yet. Bootstrap the account/user graph under an explicit tenant bypass.
    with tenant_bypass('auth.invitations.accept: resolve invitation token to tenant'):
        return await _accept_invitation(body, request, db)


async def _accept_invitation(body: InvitationAcceptInput, request: Request, db: DB):
    hashed = token_hash(body.token)
    invitation = await db.scalar(select(OrganizationInvitation).where(
        OrganizationInvitation.token_hash == hashed,
    ).limit(1))
    now = now_ms()
    if (
        invitation is None or invitation.status != 'PENDING'
        or invitation.expires_at < now
    ):
        raise PlatformError('INVITE_INVALID', '邀请链接无效或已过期', 400)

    organization_id = invitation.organization_id
    email = invitation.email.strip().lower()

    account = await db.scalar(select(Account).where(Account.email == email).limit(1))
    if account is None:
        account = Account(
            email=email, password_hash=hash_password(body.password.get_secret_value()),
            email_verified_at=now,
        )
        db.add(account)
        await db.flush()

    user = await db.scalar(select(User).where(
        User.organization_id == organization_id, User.email == email,
    ).limit(1))
    if user is None:
        username_taken = await db.scalar(select(User.id).where(
            User.organization_id == organization_id, User.username == email[:100],
        ).limit(1)) is not None
        user = User(
            organization_id=organization_id, username=_unique_username(email, username_taken),
            email=email, status=1,
            account_id=account.id, creator='system', updater='system',
        )
        db.add(user)
        await db.flush()

    membership = await db.scalar(select(UserOrganization.id).where(
        UserOrganization.account_id == account.id,
        UserOrganization.organization_id == organization_id,
    ).limit(1))
    if membership is None:
        db.add(UserOrganization(
            account_id=account.id, organization_id=organization_id, user_id=user.id,
            status='ACTIVE', is_default=False, invited_by=invitation.invited_by,
        ))

    role = await db.scalar(select(Role).where(
        Role.organization_id == organization_id, Role.code == invitation.role_code,
    ).limit(1))
    if role is not None:
        exists = await db.scalar(select(UserRole.user_id).where(
            UserRole.user_id == user.id, UserRole.role_id == role.id,
        ).limit(1))
        if exists is None:
            db.add(UserRole(
                organization_id=organization_id, user_id=user.id, role_id=role.id,
            ))

    invitation.status = 'ACCEPTED'
    invitation.accepted_at = now
    return ok({'organizationId': organization_id, 'userId': user.id})
