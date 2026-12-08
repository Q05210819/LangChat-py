import asyncio
import hashlib
import secrets
from dataclasses import dataclass

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import PlatformError
from app.auth.entities import (
    Account,
    Menu,
    Organization,
    Role,
    RoleMenu,
    Session,
    User,
    UserOrganization,
    UserRole,
    now_ms,
)
from app.auth.principal import Principal
from app.auth.schemas import LoginDTO, ProfileDTO
from app.settings import Settings
from app.tenancy.context import tenant_bypass

_password_hasher = PasswordHasher()
_dummy_hash = _password_hasher.hash(secrets.token_urlsafe(32))


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return _password_hasher.verify(encoded, password)
    except (VerificationError, InvalidHashError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Identity:
    principal: Principal
    profile: ProfileDTO
    session: Session | None
    menus: list[Menu]


async def identity(db: AsyncSession, user: User, session: Session | None = None) -> Identity:
    roles = list(await db.scalars(select(Role).join(UserRole, Role.id == UserRole.role_id).where(
        UserRole.user_id == user.id, Role.organization_id == user.organization_id,
    )))
    # ADMIN per organization: any role with code 'ADMIN' in the same org.
    is_admin = any(role.code == 'ADMIN' for role in roles)
    menus = list(await db.scalars(select(Menu).where(Menu.organization_id == user.organization_id)))
    if is_admin:
        allowed_ids = {menu.id for menu in menus}
    else:
        allowed_ids = set(await db.scalars(select(RoleMenu.menu_id).where(
            RoleMenu.role_id.in_([role.id for role in roles]),
        )))
    menu_map = {menu.id: menu for menu in menus}

    def enabled(menu):
        visited = set()
        while menu:
            if menu.is_disabled or menu.id in visited:
                return False
            visited.add(menu.id)
            menu = menu_map.get(menu.parent_id)
        return True

    granted = [menu for menu in menus if menu.id in allowed_ids and enabled(menu)]
    permissions = frozenset(menu.perms for menu in granted if menu.perms)
    route_ids = {menu.id for menu in granted}
    for menu in granted:
        parent = menu_map.get(menu.parent_id)
        while parent and parent.id not in route_ids:
            route_ids.add(parent.id)
            parent = menu_map.get(parent.parent_id)
    profile = ProfileDTO(
        user_id=user.id, username=user.username, display_name=user.real_name or user.username,
        tenant_id=user.organization_id, roles=sorted(role.code for role in roles),
        permissions=sorted(permissions),
    )
    # The principal now carries account_id from the session (or user.account_id).
    account_id = session.account_id if session else user.account_id
    if not account_id:
        # Fallback: ensure the user has an account (should not happen in normal flow).
        account = await ensure_account_for_user(db, user)
        account_id = account.id
    return Identity(
        Principal('USER', user.id, user.organization_id, user.id, permissions,
                  account_id=account_id),
        profile, session,
        [menu for menu in menus if menu.id in route_ids and enabled(menu)],
    )


async def ensure_account_for_user(db: AsyncSession, user: User) -> Account:
    """Return the global account behind ``user``, creating it when missing.

    Applies the same rules as the 0022 backfill: the email is lowercased, an email
    already claimed by another user (or an empty email) falls back to the stable
    placeholder ``<user_id>@org_default.invalid``, and the user's password hash is
    copied onto the new account. The account's membership row in the user's
    organization is created when absent. Safe to call on every login.
    """
    account = await db.get(Account, user.account_id) if user.account_id else None
    if account is None:
        email = (user.email or '').strip().lower()
        candidate = email
        if candidate:
            existing = await db.scalar(select(Account).where(Account.email == candidate))
            if existing is not None:
                claimed = await db.scalar(select(User.id).where(
                    User.account_id == existing.id, User.id != user.id,
                ).limit(1))
                if claimed is None:
                    account = existing
                else:
                    candidate = None
        if account is None:
            placeholder = f'{user.id}@org_default.invalid'
            account = await db.scalar(select(Account).where(Account.email == placeholder))
            if account is None:
                account = Account(
                    email=candidate or placeholder,
                    password_hash=getattr(user, 'password_hash', None) or '',
                )
                db.add(account)
                await db.flush()
        user.account_id = account.id
        await db.flush()
    membership = await db.scalar(select(UserOrganization.id).where(
        UserOrganization.user_id == user.id,
        UserOrganization.organization_id == user.organization_id,
    ).limit(1))
    if membership is None:
        db.add(UserOrganization(
            account_id=account.id, organization_id=user.organization_id,
            user_id=user.id, status='ACTIVE', is_default=True,
        ))
        await db.flush()
    return account


async def login(
    db: AsyncSession, settings: Settings, username: str, password: str,
    organization_slug: str | None = None,
) -> LoginDTO:
    with tenant_bypass('auth.login: resolve the global user handle before a tenant is chosen'):
        return await _login(db, settings, username, password, organization_slug)


async def _login(
    db: AsyncSession, settings: Settings, username: str, password: str,
    organization_slug: str | None = None,
) -> LoginDTO:
    # Find the user by username or email, optionally scoped to one organization's slug.
    statement = select(User).where(or_(User.username == username, User.email == username))
    if organization_slug:
        statement = statement.join(
            Organization, Organization.id == User.organization_id,
        ).where(Organization.slug == organization_slug)
        user = await db.scalar(statement.limit(1))
    else:
        # Without a slug, the same handle in several organizations is ambiguous: refuse
        # instead of silently logging the caller into an arbitrary tenant.
        matches = list(await db.scalars(statement.limit(2)))
        if len(matches) > 1:
            raise PlatformError(
                'AUTH_ORG_REQUIRED', '该用户名在多个组织中存在，请指定组织 slug 后重试', 409,
            )
        user = matches[0] if matches else None
    # Verify password against the account's hash (not the user's).
    if user is None or user.status != 1:
        # Constant‑time comparison regardless of user existence.
        await asyncio.to_thread(verify_password, _dummy_hash, password)
        raise PlatformError('AUTH_1001', '用户名或密码错误', 401)

    # Ensure the user has an account, then verify against account.password_hash.
    account = await ensure_account_for_user(db, user)
    now = now_ms()

    # Account lockout is checked before password verification so a locked account cannot be
    # probed even with the correct password.
    if account.locked_until and account.locked_until > now:
        raise PlatformError('AUTH_1002', '账户已被锁定，请稍后再试', 423)

    valid = await asyncio.to_thread(verify_password, account.password_hash, password)
    if not valid:
        # Persist the failure counter even though the request ultimately raises, so lockout
        # survives the request transaction. ``login`` runs on a plain (non-begin) session.
        account.failed_attempts = (account.failed_attempts or 0) + 1
        if account.failed_attempts >= settings.login_max_failed_attempts:
            account.locked_until = now + settings.login_lockout_seconds * 1000
        await db.commit()
        raise PlatformError('AUTH_1001', '用户名或密码错误', 401)

    # Successful login clears any accumulated failures and records the timestamp.
    account.failed_attempts = 0
    account.locked_until = None
    account.last_login_at = now

    # Rehash if the password hash is outdated.
    if _password_hasher.check_needs_rehash(account.password_hash):
        account.password_hash = await asyncio.to_thread(hash_password, password)

    raw = secrets.token_urlsafe(32)
    session = Session(
        token_hash=token_hash(raw), user_id=user.id, account_id=account.id,
        organization_id=user.organization_id, auth_method='LOCAL',
        expires_at=now_ms() + settings.session_ttl_seconds * 1000,
    )
    db.add(session)
    current = await identity(db, user, session)
    return LoginDTO(**current.profile.model_dump(), token_value=raw)


async def list_organizations(
    db: AsyncSession, account_id: str, current_organization_id: str,
) -> list[dict]:
    """Every organization an account may switch to.

    The membership table is tenant-scoped, so without a bypass the ORM filter would
    restrict the result to the session's *current* organization. This deliberately spans
    tenants under an explicit bypass, but stays safe because the only membership rows it
    reads are the authenticated account's own (``account_id`` is always taken from the
    session, never from caller input).
    """
    with tenant_bypass(
        'auth.list_organizations: list every ACTIVE membership of the authenticated account',
    ):
        rows = (await db.execute(
            select(Organization, UserOrganization)
            .join(UserOrganization, UserOrganization.organization_id == Organization.id)
            .where(
                UserOrganization.account_id == account_id,
                UserOrganization.status == 'ACTIVE',
                Organization.status == 'ACTIVE',
            )
            .order_by(UserOrganization.is_default.desc(), Organization.name)
        )).all()
    return [
        {
            'id': organization.id,
            'name': organization.name,
            'slug': organization.slug,
            'isCurrent': organization.id == current_organization_id,
            'isDefault': bool(membership.is_default),
        }
        for organization, membership in rows
    ]


async def switch_organization(
    db: AsyncSession, session_id: str | None, account_id: str | None,
    organization_slug: str,
) -> Identity:
    """Move the current session to another organization the account belongs to.

    The membership lookup crosses organizations (the caller is still inside the old
    tenant), so it runs under ``tenant_bypass``. Only an ACTIVE membership of the
    authenticated account is accepted; the session row then points at the target
    organization's user, and the caller keeps the same opaque token.
    """
    if not session_id or not account_id:
        raise PlatformError('AUTH_ORG_SWITCH_DENIED', '当前凭据无法切换组织', 403)
    with tenant_bypass('auth.switch_organization: move the session to another membership'):
        membership = await db.scalar(
            select(UserOrganization)
            .join(Organization, Organization.id == UserOrganization.organization_id)
            .where(
                UserOrganization.account_id == account_id,
                Organization.slug == organization_slug,
                UserOrganization.status == 'ACTIVE',
                Organization.status == 'ACTIVE',
            )
            .limit(1)
        )
        if membership is None:
            raise PlatformError('AUTH_ORG_NOT_MEMBER', '当前账号不属于该组织', 403)
        user = await db.get(User, membership.user_id)
        if user is None or user.status != 1:
            raise PlatformError('AUTH_ORG_INACTIVE', '该组织下的账号不可用', 403)
        await db.execute(
            update(Session)
            .where(Session.id == session_id)
            .values(
                user_id=user.id,
                organization_id=user.organization_id,
                active_org_switched_at=now_ms(),
            )
        )
        session = await db.get(Session, session_id)
        return await identity(db, user, session)


async def authenticate(db: AsyncSession, raw: str | None, settings: Settings) -> Identity:
    with tenant_bypass('auth.authenticate: resolve the session token before a tenant is known'):
        return await _authenticate(db, raw, settings)


async def _authenticate(db: AsyncSession, raw: str | None, settings: Settings) -> Identity:
    if not raw or len(raw) > 512:
        raise PlatformError('AUTH_401', '未登录或登录已过期', 401)
    # Join sessions with users (account_id is already on the session).
    result = (await db.execute(
        select(Session, User)
        .join(User, Session.user_id == User.id)
        .where(
            Session.token_hash == token_hash(raw),
            Session.revoked_at.is_(None),
            Session.expires_at > now_ms(),
            User.status == 1,
        )
    )).first()
    if result is None:
        raise PlatformError('AUTH_401', '未登录或登录已过期', 401)
    session, user = result
    # The session already carries the correct organization_id and account_id.
    return await identity(db, user, session)
