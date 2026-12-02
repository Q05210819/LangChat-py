from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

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


class Organization(Identity, Base):
    __tablename__ = 'organizations'
    name: Mapped[str] = mapped_column(String(200))


class User(Identity, Audit, Base):
    __tablename__ = 'users'
    __table_args__ = (UniqueConstraint('organization_id', 'username'),)
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id'), index=True)
    username: Mapped[str] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(Text)
    real_name: Mapped[str | None] = mapped_column(String(200))
    sex: Mapped[str | None] = mapped_column(String(20))
    phone: Mapped[str | None] = mapped_column(String(50))
    email: Mapped[str | None] = mapped_column(String(254))
    avatar: Mapped[str | None] = mapped_column(String(2000))
    dept_id: Mapped[str | None] = mapped_column(String(50))
    status: Mapped[int] = mapped_column(Integer, default=1)


class Role(Identity, Audit, Base):
    __tablename__ = 'roles'
    __table_args__ = (UniqueConstraint('organization_id', 'code'),)
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id'), index=True)
    name: Mapped[str] = mapped_column(String(200))
    code: Mapped[str] = mapped_column(String(100))
    description: Mapped[str | None] = mapped_column(Text)
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)


class Menu(Identity, Audit, Base):
    __tablename__ = 'menus'
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id'), index=True)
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
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    role_id: Mapped[str] = mapped_column(ForeignKey('roles.id', ondelete='CASCADE'), primary_key=True)


class RoleMenu(Base):
    __tablename__ = 'role_menus'
    role_id: Mapped[str] = mapped_column(ForeignKey('roles.id', ondelete='CASCADE'), primary_key=True)
    menu_id: Mapped[str] = mapped_column(ForeignKey('menus.id', ondelete='CASCADE'), primary_key=True)


class Session(Identity, Base):
    __tablename__ = 'sessions'
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[str] = mapped_column(ForeignKey('users.id', ondelete='CASCADE'), index=True)
    expires_at: Mapped[int] = mapped_column(BigInteger, index=True)
    revoked_at: Mapped[int | None] = mapped_column(BigInteger)


class Credential(Identity, Audit, Base):
    __tablename__ = 'credentials'
    organization_id: Mapped[str] = mapped_column(ForeignKey('organizations.id'), index=True)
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
        ForeignKey('organizations.id'), index=True,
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

    organization_id: Mapped[str] = mapped_column(
        ForeignKey('organizations.id'), index=True,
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
        ForeignKey('organizations.id'), index=True,
    )
    provider_key: Mapped[str] = mapped_column(String(50))
    local_permission: Mapped[str] = mapped_column(String(100))
    resource_kind: Mapped[str] = mapped_column(String(50))
    action: Mapped[str] = mapped_column(String(20))
    external_code: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    creator: Mapped[str | None] = mapped_column(String(50))
    create_time: Mapped[int] = mapped_column(BigInteger, default=now_ms)
