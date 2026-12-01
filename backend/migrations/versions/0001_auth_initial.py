"""auth initial schema: organizations, users, roles, menus, sessions, credentials

Revision ID: 0001_auth_initial
Revises:
Create Date: 2026-12-01

Immutable once released. The schema is written out explicitly (no ORM imports, no
metadata.create_all). Column order, types and nullability mirror app/auth/entities.py as of
this revision. The ORM declares no naming convention, so constraints use PostgreSQL's
default names and indexes use SQLAlchemy's default ``ix_<table>_<column>``; a PostgreSQL
database built here matches one built by ``create_all``. Defaults are applied by the ORM,
so no server defaults are declared.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_auth_initial"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _identity_audit_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False),
        sa.Column("update_time", sa.BigInteger(), nullable=False),
    ]


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="organizations_pkey"),
    )

    op.create_table(
        "users",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("username", sa.String(100), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("real_name", sa.String(200), nullable=True),
        sa.Column("sex", sa.String(20), nullable=True),
        sa.Column("phone", sa.String(50), nullable=True),
        sa.Column("email", sa.String(254), nullable=True),
        sa.Column("avatar", sa.String(2000), nullable=True),
        sa.Column("dept_id", sa.String(50), nullable=True),
        sa.Column("status", sa.Integer(), nullable=False),
        *_identity_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="users_pkey"),
        sa.UniqueConstraint(
            "organization_id", "username", name="users_organization_id_username_key"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="users_organization_id_fkey"
        ),
    )
    op.create_index("ix_users_organization_id", "users", ["organization_id"])

    op.create_table(
        "roles",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("code", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("builtin", sa.Boolean(), nullable=False),
        *_identity_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="roles_pkey"),
        sa.UniqueConstraint("organization_id", "code", name="roles_organization_id_code_key"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="roles_organization_id_fkey"
        ),
    )
    op.create_index("ix_roles_organization_id", "roles", ["organization_id"])

    op.create_table(
        "menus",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("parent_id", sa.String(50), nullable=True),
        sa.Column("path", sa.String(2000), nullable=True),
        sa.Column("perms", sa.String(200), nullable=True),
        sa.Column("type", sa.String(20), nullable=False),
        sa.Column("order_no", sa.Integer(), nullable=False),
        sa.Column("icon", sa.String(200), nullable=True),
        sa.Column("component", sa.String(500), nullable=True),
        sa.Column("is_disabled", sa.Boolean(), nullable=False),
        sa.Column("is_ext", sa.Boolean(), nullable=False),
        sa.Column("is_keepalive", sa.Boolean(), nullable=False),
        sa.Column("is_show", sa.Boolean(), nullable=False),
        *_identity_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="menus_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="menus_organization_id_fkey"
        ),
        sa.ForeignKeyConstraint(["parent_id"], ["menus.id"], name="menus_parent_id_fkey"),
    )
    op.create_index("ix_menus_organization_id", "menus", ["organization_id"])

    op.create_table(
        "user_roles",
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("role_id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("user_id", "role_id", name="user_roles_pkey"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="user_roles_user_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name="user_roles_role_id_fkey", ondelete="CASCADE"
        ),
    )

    op.create_table(
        "role_menus",
        sa.Column("role_id", sa.String(50), nullable=False),
        sa.Column("menu_id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("role_id", "menu_id", name="role_menus_pkey"),
        sa.ForeignKeyConstraint(
            ["role_id"], ["roles.id"], name="role_menus_role_id_fkey", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["menu_id"], ["menus.id"], name="role_menus_menu_id_fkey", ondelete="CASCADE"
        ),
    )

    op.create_table(
        "sessions",
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(50), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("revoked_at", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        sa.PrimaryKeyConstraint("id", name="sessions_pkey"),
        sa.UniqueConstraint("token_hash", name="sessions_token_hash_key"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="sessions_user_id_fkey", ondelete="CASCADE"
        ),
    )
    op.create_index("ix_sessions_user_id", "sessions", ["user_id"])
    op.create_index("ix_sessions_expires_at", "sessions", ["expires_at"])

    op.create_table(
        "credentials",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("purpose", sa.String(100), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("key_version", sa.String(50), nullable=False),
        *_identity_audit_columns(),
        sa.PrimaryKeyConstraint("id", name="credentials_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="credentials_organization_id_fkey"
        ),
    )
    op.create_index("ix_credentials_organization_id", "credentials", ["organization_id"])


def downgrade() -> None:
    op.drop_index("ix_credentials_organization_id", table_name="credentials")
    op.drop_table("credentials")
    op.drop_index("ix_sessions_expires_at", table_name="sessions")
    op.drop_index("ix_sessions_user_id", table_name="sessions")
    op.drop_table("sessions")
    op.drop_table("role_menus")
    op.drop_table("user_roles")
    op.drop_index("ix_menus_organization_id", table_name="menus")
    op.drop_table("menus")
    op.drop_index("ix_roles_organization_id", table_name="roles")
    op.drop_table("roles")
    op.drop_index("ix_users_organization_id", table_name="users")
    op.drop_table("users")
    op.drop_table("organizations")
