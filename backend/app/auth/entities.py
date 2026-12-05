from datetime import UTC, datetime
from typing import ClassVar
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as OrmSession

from app.db import Base


def now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


class Identity:
    id: Mapped[str] = mapped_column(String(50), primary_key=True, default=lambda: uuid4().hex)


class Audit:
    creator: Mapped[str | None] = mapped_column(String(50))
    updater: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    update_time: Mapped[int] = mapped_column(BigInteger, default=now_ms, onupdate=now_ms)


class Organization(Identity, Audit, Base):
    __tablename__ = 'organizations'
    # Slugs are the public login/tenant handle, so they must be globally unique.
    __table_args__ = (Index('uq_organizations_slug', 'slug', unique=True),)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE')
    owner_account_id: Mapped[str | None] = mapped_column(ForeignKey('accounts.id'))
    plan_id: Mapped[str | None] = mapped_column(String(50))
    trial_ends_at: Mapped[int | None] = mapped_column(BigInteger)
    suspended_at: Mapped[int | None] = mapped_column(BigInteger)
    # Lifecycle is separate from billing ``status`` (SUSPENDED still means read-only,
    # spend-blocked). The authority for activation/deletion gating is ``lifecycle_state``.
    lifecycle_state: Mapped[str] = mapped_column(
        String(20), default='ACTIVE', server_default='ACTIVE',
    )
    deactivated_at: Mapped[int | None] = mapped_column(BigInteger)
    deleted_at: Mapped[int | None] = mapped_column(BigInteger)
    data_region: Mapped[str] = mapped_column(String(32), default='default')
    settings_json: Mapped[str] = mapped_column(Text, default='{}')


class User(Identity, Audit, Base):
    __tablename__ = 'users'
    __table_args__ = (UniqueConstraint('organization_id', 'username'),)
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    username: Mapped[str] = mapped_column(String(100))
    # Transient bridge for callers that still pass a password while creating a user.
    # It is never stored on ``users``: ``before_flush`` materializes the global
    # ``Account`` that owns the hash. See migration 0028.
    password_hash: ClassVar[str | None] = None
    real_name: Mapped[str | None] = mapped_column(String(200))
    sex: Mapped[str | None] = mapped_column(String(20))
    phone: Mapped[str | None] = mapped_column(String(50))
    email: Mapped[str | None] = mapped_column(String(254))
    avatar: Mapped[str | None] = mapped_column(String(2000))
    dept_id: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[int] = mapped_column(Integer, default=1)
    account_id: Mapped[str] = mapped_column(ForeignKey('accounts.id'), nullable=False)


class Role(Identity, Audit, Base):
    __tablename__ = 'roles'
    __table_args__ = (UniqueConstraint('organization_id', 'code'),)
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)


class Menu(Identity, Audit, Base):
    __tablename__ = 'menus'
    __table_args__ = (
        Index('ix_menus_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    name: Mapped[str] = mapped_column(String(200))
    parent_id: Mapped[str | None] = mapped_column(ForeignKey('menus.id'))
    path: Mapped[str | None] = mapped_column(String(2000))
    perms: Mapped[str | None] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(20), default='MENU')
    order_no: Mapped[int] = mapped_column(Integer, default=0)
    icon: Mapped[str | None] = mapped_column(String(200))
    component: Mapped[str | None] = mapped_column(String(500))
    is_disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    is_ext: Mapped[bool] = mapped_column(Boolean, default=False)
    is_keepalive: Mapped[bool] = mapped_column(Boolean, default=True)
    is_show: Mapped[bool] = mapped_column(Boolean, default=True)


class UserRole(Base):
    __tablename__ = 'user_roles'
    __table_args__ = (
        Index('ix_user_roles_organization_id_user_id', 'organization_id', 'user_id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    role_id: Mapped[str] = mapped_column(ForeignKey('roles.id', ondelete='CASCADE'), primary_key=True)


class RoleMenu(Base):
    __tablename__ = 'role_menus'
    __table_args__ = (
        Index('ix_role_menus_organization_id_role_id', 'organization_id', 'role_id'),
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    role_id: Mapped[str] = mapped_column(ForeignKey('roles.id', ondelete='CASCADE'), primary_key=True)
    menu_id: Mapped[str] = mapped_column(ForeignKey('menus.id', ondelete='CASCADE'), primary_key=True)


class Session(Identity, Base):
    __tablename__ = 'sessions'
    __table_args__ = (
        Index('ix_sessions_organization_id_id', 'organization_id', 'id'),
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey('accounts.id'), index=True)
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    auth_method: Mapped[str] = mapped_column(String(20), default='LOCAL')
    active_org_switched_at: Mapped[int | None] = mapped_column(BigInteger)
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger)


class Credential(Identity, Audit, Base):
    __tablename__ = 'credentials'
    __table_args__ = (
        Index('ix_credentials_organization_id_id', 'organization_id', 'id'),
    )
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id', ondelete='CASCADE'), index=True)
    purpose: Mapped[str] = mapped_column(String(100))
    ciphertext: Mapped[str] = mapped_column(Text)
    key_version: Mapped[str] = mapped_column(String(50))


class Department(Identity, Audit, Base):
    """Organization-scoped department tree node.

    ``ancestor_path`` is a materialized ``/id/.../`` prefix that lets DEPT_AND_SUB scope
    compile a descendant filter without recursive SQL. ``users.dept_id`` remains the
    compatibility projection of the member's primary department.
    """

    __tablename__ = 'departments'
    __table_args__ = (UniqueConstraint('organization_id', 'code'),)

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str | None] = mapped_column(String(100))
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey('departments.id'), index=True,
    )
    ancestor_path: Mapped[str | None] = mapped_column(Text)
    status: Mapped[int] = mapped_column(Integer, default=1)


class UserDepartment(Base):
    """Membership of a user in a department; at most one row is ``is_primary``."""

    __tablename__ = 'user_departments'
    __table_args__ = (
        Index('ix_user_departments_organization_id_user_id', 'organization_id', 'user_id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'),
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey('users.id', ondelete='CASCADE'), primary_key=True,
    )
    department_id: Mapped[str] = mapped_column(
        ForeignKey('departments.id', ondelete='CASCADE'), primary_key=True, index=True,
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)


class DataScopeGrant(Identity, Audit, Base):
    """Data scope grant for a USER or ROLE subject on a resource kind.

    User grants and role grants combine (AND / stricter result). An empty grant set means
    the resolver falls back to SELF. Unknown scope types fail closed.
    """

    __tablename__ = 'aigc_data_scope_grant'
    __table_args__ = (
        Index('ix_aigc_data_scope_grant_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    subject_type: Mapped[str] = mapped_column(String(20))
    subject_id: Mapped[str] = mapped_column(String(50), index=True)
    resource_kind: Mapped[str] = mapped_column(String(50), index=True)
    scope_type: Mapped[str] = mapped_column(String(20))
    custom_scope_json: Mapped[str | None] = mapped_column(Text)


class BusinessPermissionMap(Identity, Base):
    """Maps a local permission to an external provider permission code.

    Disabled by default: when no provider is configured the local RBAC decision is used and
    this table is never consulted, so an unused map cannot masquerade as an integration.
    """

    __tablename__ = 'aigc_business_permission_map'
    __table_args__ = (
        UniqueConstraint('organization_id', 'provider_key', 'resource_kind', 'action'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    provider_key: Mapped[str] = mapped_column(String(50))
    local_permission: Mapped[str] = mapped_column(String(100))
    resource_kind: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(20))
    external_code: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)


class Account(Identity, Audit, Base):
    """Global identity table, not tenant-scoped."""

    __tablename__ = 'accounts'
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    email_verified_at: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[int] = mapped_column(Integer, default=1)
    last_login_at: Mapped[int | None] = mapped_column(BigInteger)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[int | None] = mapped_column(BigInteger)


class UserOrganization(Base):
    __tablename__ = 'user_organizations'
    __table_args__ = (
        Index('ix_user_organizations_organization_id_id', 'organization_id', 'id'),

        UniqueConstraint('account_id', 'organization_id'),
        Index('ix_user_organizations_organization_id', 'organization_id'),
        Index('ix_user_organizations_account_id', 'account_id'),
    )

    id: Mapped[str] = mapped_column(String(50), primary_key=True, default=lambda: uuid4().hex)
    account_id: Mapped[str] = mapped_column(
        ForeignKey('accounts.id', ondelete='CASCADE')
    )
    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE')
    )
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id'))
    status: Mapped[str] = mapped_column(String(20), default='ACTIVE')
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    role_rank: Mapped[int | None] = mapped_column(Integer)
    joined_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    invited_by: Mapped[str | None] = mapped_column(String(50))


class AccountTrialGrant(Identity, Base):
    __tablename__ = 'account_trial_grants'
    __table_args__ = (
        UniqueConstraint('account_id', 'plan_code'),
    )

    account_id: Mapped[str] = mapped_column(
        ForeignKey('accounts.id', ondelete='CASCADE')
    )
    plan_code: Mapped[str] = mapped_column(String(100))
    granted_at: Mapped[int] = mapped_column(BigInteger, default=now_ms)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(String(200))


class EmailVerificationToken(Identity, Audit, Base):
    """Single-use email verification token for a global account.

    Only the SHA-256 hash of the token is stored; the raw value travels solely in the
    verification link. ``consumed_at`` makes redemption idempotent and one-shot.
    """

    __tablename__ = 'email_verification_tokens'

    account_id: Mapped[str] = mapped_column(
        ForeignKey('accounts.id', ondelete='CASCADE'), index=True,
    )
    email: Mapped[str] = mapped_column(String(254))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[int] = mapped_column(BigInteger)
    consumed_at: Mapped[int | None] = mapped_column(BigInteger)


class OrganizationInvitation(Identity, Audit, Base):
    """Invitation for an email to join an organization with a given role code."""

    __tablename__ = 'organization_invitations'
    __table_args__ = (
        Index('ix_organization_invitations_organization_id_id', 'organization_id', 'id'),
    )

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id', ondelete='CASCADE'), index=True,
    )
    email: Mapped[str] = mapped_column(String(254), index=True)
    role_code: Mapped[str] = mapped_column(String(50))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[str | None] = mapped_column(String(50))
    expires_at: Mapped[int] = mapped_column(BigInteger)
    accepted_at: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default='PENDING')


@event.listens_for(OrmSession, 'before_flush')
def _materialize_account_for_new_user(session, _flush_context, _instances) -> None:
    """Give a new ``User`` the global ``Account`` that now owns its password.

    Wave 2-C moved password hashes from ``users`` to ``accounts`` (migration 0028).
    Legacy call sites still construct ``User(..., password_hash=...)`` while the
    row has no ``account_id``; the transient attribute is consumed here so the
    user is inserted with a real account and no lost password. Users added with
    an ``account_id`` already set (signup/provisioning) are left untouched.
    """
    pending = [obj for obj in session.new if isinstance(obj, Account)]
    emails = {account.email for account in pending}
    for user in session.new:
        if not isinstance(user, User) or user.account_id:
            continue
        plaintext = getattr(user, 'password_hash', None)
        if not plaintext:
            continue
        if user.id is None:
            user.id = uuid4().hex
        email = (user.email or '').strip().lower()
        if not email or email in emails:
            email = f'{user.id}@relocated.invalid'
        else:
            with session.no_autoflush:
                claimed = session.execute(
                    select(Account.id).where(Account.email == email)
                ).first()
            if claimed is not None:
                email = f'{user.id}@relocated.invalid'
        account = Account(id=uuid4().hex, email=email, password_hash=plaintext)
        session.add(account)
        user.account_id = account.id
        emails.add(email)
