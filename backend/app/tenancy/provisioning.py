"""Single-transaction tenant provisioning for self-service signup (SaaS Wave 1-G).

One call creates the whole account/organization graph atomically so a partial signup can
never leave an orphan account or an organization without an owner:

    Account -> Organization(owner) -> User(owner) -> UserOrganization
            -> per-organization roles + menus -> ADMIN grant -> optional trial grant
            -> email verification token

The caller owns the surrounding transaction; any failure (including a slug/email race that
turns into ``IntegrityError``) aborts the whole thing. Only the ``tenant`` tables that exist
in Wave 1 are written; billing plans, subscriptions and usage meters arrive in later waves.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import (
    Account,
    AccountTrialGrant,
    EmailVerificationToken,
    Menu,
    Organization,
    OrganizationInvitation,
    Role,
    RoleMenu,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.seed import DEFAULT_MENUS, DEFAULT_ROLE_MENUS, DEFAULT_ROLES
from app.auth.service import hash_password, token_hash
from app.billing.entities import (
    SUB_STATUS_ACTIVE,
    SUB_STATUS_TRIALING,
    Plan,
    Subscription,
)
from app.features.resolver import invalidate_feature_cache
from app.settings import Settings
from app.tenancy.context import tenant_bypass


@dataclass
class ProvisionResult:
    account: Account
    organization: Organization
    user: User
    verification_token: str


def generate_token() -> tuple[str, str]:
    """Return ``(raw_token, token_hash)`` for a single-use bearer token."""
    raw = secrets.token_urlsafe(32)
    return raw, token_hash(raw)


async def seed_organization_auth(db: AsyncSession, organization_id: str) -> dict[str, str]:
    """Clone the default roles and menus into ``organization_id``.

    Menus must exist for a role to grant any permission (``require_permission`` checks the
    set of menu permissions), so a freshly provisioned owner is only usable once the
    catalogue is present. Returns a mapping of role code -> new role id.
    """
    role_ids: dict[str, str] = {}
    for _role_id, name, code, description in DEFAULT_ROLES:
        role = Role(
            id=uuid4().hex, organization_id=organization_id, name=name, code=code,
            description=description, builtin=True, creator='system', updater='system',
        )
        db.add(role)
        role_ids[code] = role.id
    await db.flush()

    menu_ids = {row[0]: uuid4().hex for row in DEFAULT_MENUS}
    for (
        old_id, name, parent_id, path, perms, menu_type, order_no, icon, component, disabled,
    ) in DEFAULT_MENUS:
        db.add(Menu(
            id=menu_ids[old_id], organization_id=organization_id, name=name,
            parent_id=menu_ids.get(parent_id) if parent_id else None, path=path,
            perms=perms, type=menu_type, order_no=order_no, icon=icon, component=component,
            is_disabled=disabled, is_ext=False,
            is_keepalive=old_id != 'menu_datasource_detail',
            is_show=old_id != 'menu_datasource_detail',
            creator='system', updater='system',
        ))
        # Flush per row: SQLite enforces the self-referential parent FK during inserts,
        # so a child menu must land after its parent.
        await db.flush()

    old_role_code = {role_id: code for role_id, _name, code, _desc in DEFAULT_ROLES}
    for old_role_id, old_menu_ids in DEFAULT_ROLE_MENUS.items():
        role_id = role_ids[old_role_code[old_role_id]]
        for old_menu_id in old_menu_ids:
            db.add(RoleMenu(
                organization_id=organization_id, role_id=role_id,
                menu_id=menu_ids[old_menu_id],
            ))
    await db.flush()
    return role_ids


async def check_slug_available(db: AsyncSession, slug: str) -> bool:
    existing = await db.scalar(
        select(Organization.id).where(Organization.slug == slug).limit(1),
    )
    return existing is None


async def account_email_taken(db: AsyncSession, email: str) -> bool:
    existing = await db.scalar(select(Account.id).where(Account.email == email).limit(1))
    return existing is not None


async def organization_seat_usage(db: AsyncSession, organization_id: str) -> tuple[int, int]:
    """Return ``(active_members, pending_invitation_count)`` for seat quota checks."""
    members = await db.scalar(
        select(func.count()).select_from(UserOrganization).where(
            UserOrganization.organization_id == organization_id,
        ),
    )
    pending = await db.scalar(
        select(func.count()).select_from(OrganizationInvitation).where(
            OrganizationInvitation.organization_id == organization_id,
            OrganizationInvitation.status == 'PENDING',
        ),
    )
    return int(members or 0), int(pending or 0)


async def provision_account_organization(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    org_name: str,
    slug: str,
    username: str | None = None,
) -> ProvisionResult:
    """Provision Account+Organization+owner+membership+trial in one transaction.

    Pre-checks give a business-recognizable error before any write; the unique ``slug``
    index is the race backstop that converts a concurrent duplicate into a rollback.
    This is a cross-tenant bootstrap (no organization exists yet), so the whole write
    runs under an explicit, inventoried ``tenant_bypass``.
    """
    with tenant_bypass('tenancy.provisioning: bootstrap a new account/organization graph'):
        return await _provision_account_organization(
            db, settings, email=email, password=password, org_name=org_name,
            slug=slug, username=username,
        )


async def _provision_account_organization(
    db: AsyncSession,
    settings: Settings,
    *,
    email: str,
    password: str,
    org_name: str,
    slug: str,
    username: str | None = None,
) -> ProvisionResult:
    email = email.strip().lower()
    slug = slug.strip().lower()
    if not await check_slug_available(db, slug):
        raise PlatformError('SIGNUP_SLUG_TAKEN', '该组织标识已被占用，请更换', 409)
    if await account_email_taken(db, email):
        raise PlatformError('SIGNUP_EMAIL_TAKEN', '该邮箱已注册，请直接登录', 409)

    try:
        account = Account(email=email, password_hash=hash_password(password))
        db.add(account)
        await db.flush()

        organization = Organization(
            id=uuid4().hex, name=org_name.strip(), slug=slug,
            owner_account_id=account.id,
        )
        db.add(organization)
        await db.flush()

        owner_username = (username or email)[:100]
        user = User(
            organization_id=organization.id, username=owner_username,
            email=email, status=1,
            account_id=account.id, real_name=org_name.strip(),
            creator='system', updater='system',
        )
        db.add(user)
        await db.flush()

        db.add(UserOrganization(
            account_id=account.id, organization_id=organization.id, user_id=user.id,
            status='ACTIVE', is_default=True, invited_by=None,
        ))

        role_ids = await seed_organization_auth(db, organization.id)
        db.add(UserRole(
            organization_id=organization.id, user_id=user.id,
            role_id=role_ids['ADMIN'],
        ))

        if settings.trial_enabled:
            organization.trial_ends_at = now_ms() + settings.trial_days * 86400 * 1000
            db.add(AccountTrialGrant(
                account_id=account.id, plan_code=settings.trial_plan_code,
                reason='self-signup',
            ))
        await _attach_default_subscription(db, settings, organization)
        await db.flush()

        raw_token = await issue_verification_token(db, account, email, settings)
        await db.flush()
    except IntegrityError as exc:
        # A concurrent signup won the slug/email race; make it a clean business error.
        raise PlatformError(
            'SIGNUP_409_CONFLICT', '组织标识或邮箱已被占用，请更换后重试', 409,
        ) from exc

    return ProvisionResult(
        account=account, organization=organization, user=user,
        verification_token=raw_token,
    )


async def _claim_trial_grant(db: AsyncSession, account_id: str, plan_code: str) -> bool:
    """Reserve the account's one-time trial grant and report whether it was won.

    ``(account_id, plan_code)`` is the hard backstop, so the pre-check only keeps the
    common path free of a failed insert. A concurrent claim makes the insert violate that
    unique constraint; the savepoint rolls back just the grant, leaving the surrounding
    organization transaction usable and the caller on the free/default plan.
    """
    consumed = await db.scalar(
        select(AccountTrialGrant.id).where(
            AccountTrialGrant.account_id == account_id,
            AccountTrialGrant.plan_code == plan_code,
        ).limit(1),
    )
    if consumed is not None:
        return False
    try:
        async with db.begin_nested():
            db.add(AccountTrialGrant(
                account_id=account_id, plan_code=plan_code,
                reason='create-organization',
            ))
            await db.flush()
    except IntegrityError:
        return False
    return True


async def create_organization_for_account(
    db: AsyncSession,
    settings: Settings,
    *,
    account_id: str,
    name: str,
    slug: str,
) -> Organization:
    """Create an additional organization owned by an existing global account.

    The account already belongs to at least one organization, so this is a cross-tenant
    bootstrap: it runs under an explicit ``tenant_bypass`` and the only account it ever
    touches is the authenticated ``account_id`` chosen by the caller. The creator is
    recorded as the organization's ``owner_account_id`` and holds its per-organization
    ``ADMIN`` role, so the new tenant is immediately listed by
    :func:`app.auth.service.list_organizations`.

    The one-time free trial belongs to the *account*: only the first organization it
    creates (or receives at signup) gets a ``TRIALING`` subscription. Every later
    organization starts on the normal free/default plan and never re-issues the trial.
    """
    with tenant_bypass(
        'tenancy.provisioning: create a new organization owned by an existing account',
    ):
        return await _create_organization_for_account(
            db, settings, account_id=account_id, name=name, slug=slug,
        )


async def _create_organization_for_account(
    db: AsyncSession,
    settings: Settings,
    *,
    account_id: str,
    name: str,
    slug: str,
) -> Organization:
    account = await db.get(Account, account_id)
    if account is None:
        raise PlatformError('COMMON_404', '账户不存在', 404)

    slug = slug.strip().lower()
    if not await check_slug_available(db, slug):
        raise PlatformError('SIGNUP_SLUG_TAKEN', '该组织标识已被占用，请更换', 409)

    trial_granted = (
        await _claim_trial_grant(db, account.id, settings.trial_plan_code)
        if settings.trial_enabled else False
    )

    try:
        organization = Organization(
            id=uuid4().hex, name=name.strip(), slug=slug,
            owner_account_id=account.id,
        )
        db.add(organization)
        await db.flush()

        # A fresh organization cannot collide on (organization_id, username), so the
        # account's own email is a stable, recognizable handle for the owner's user row.
        user = User(
            organization_id=organization.id, username=(account.email or account.id)[:100],
            email=account.email, status=1, account_id=account.id,
            real_name=name.strip(), creator=account.id, updater=account.id,
        )
        db.add(user)
        await db.flush()

        db.add(UserOrganization(
            account_id=account.id, organization_id=organization.id, user_id=user.id,
            status='ACTIVE', is_default=False, invited_by=None,
        ))

        role_ids = await seed_organization_auth(db, organization.id)
        db.add(UserRole(
            organization_id=organization.id, user_id=user.id,
            role_id=role_ids['ADMIN'],
        ))

        if trial_granted:
            organization.trial_ends_at = now_ms() + settings.trial_days * 86400 * 1000
        await _attach_default_subscription(
            db, settings, organization, use_trial=trial_granted,
        )
        await db.flush()
    except IntegrityError as exc:
        # A concurrent request won the slug race; make it a clean business error.
        raise PlatformError(
            'SIGNUP_409_CONFLICT', '组织标识已被占用，请更换后重试', 409,
        ) from exc

    return organization


async def _attach_default_subscription(
    db: AsyncSession,
    settings: Settings,
    organization: Organization,
    *,
    use_trial: bool | None = None,
) -> None:
    """Give a freshly provisioned organization its starting plan.

    ``use_trial`` defaults to the deployment switch, which is the signup behaviour. The
    create-organization path passes the outcome of its one-time grant claim, so an
    account that already consumed its trial starts on ``FREE`` (``ACTIVE``) and a first
    organization starts on the trial plan (``TRIALING``). When the catalogue has no such
    plan row (unit-test databases built with ``metadata.create_all`` and no seed) nothing
    is written and the org stays unlimited, preserving the pre-billing behaviour every
    legacy test relies on.
    """
    trial = settings.trial_enabled if use_trial is None else use_trial
    code = settings.trial_plan_code if trial else 'FREE'
    plan = await db.scalar(select(Plan).where(Plan.code == code))
    if plan is None and trial:
        plan = await db.scalar(select(Plan).where(Plan.code == 'FREE'))
    if plan is None:
        return
    now = now_ms()
    period_ms = (
        max(settings.trial_days, 1) * 86400 * 1000
        if trial else 30 * 86400 * 1000
    )
    organization.plan_id = plan.id
    db.add(Subscription(
        organization_id=organization.id,
        plan_id=plan.id,
        status=SUB_STATUS_TRIALING if trial else SUB_STATUS_ACTIVE,
        current_period_start=now,
        current_period_end=now + period_ms,
        trial_ends_at=now + period_ms if trial else None,
        seats=0,
    ))
    invalidate_feature_cache(organization.id)


async def issue_verification_token(
    db: AsyncSession, account: Account, email: str, settings: Settings,
) -> str:
    raw, hashed = generate_token()
    db.add(EmailVerificationToken(
        account_id=account.id, email=email, token_hash=hashed,
        expires_at=now_ms() + settings.email_verification_ttl_seconds * 1000,
    ))
    return raw


def verification_url(settings: Settings, raw_token: str) -> str:
    base = settings.app_base_url.rstrip('/')
    return f'{base}/verify-email?token={raw_token}'


def invitation_url(settings: Settings, raw_token: str) -> str:
    base = settings.app_base_url.rstrip('/')
    return f'{base}/accept-invitation?token={raw_token}'
