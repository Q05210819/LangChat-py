"""Signup and invitation tables (SaaS Wave 1-G)

Revision ID: 0026_signup_invitations
Revises: 0025_child_org_backfill
Create Date: 2026-12-05

Self-service signup and organization invitations need two new tables and a public
tenant handle:

- ``email_verification_tokens``: single-use, hashed verification token per account.
- ``organization_invitations``: pending invites for an email to join an organization.
- ``uq_organizations_slug``: the slug is the login/tenant handle, so it must be unique.

Pure DDL, so offline ``--sql`` emits exactly the same statements. No data backfill.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026_signup_invitations"
down_revision: str | Sequence[str] | None = "0025_child_org_backfill"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    _create_email_verification_tokens()
    _create_organization_invitations()
    op.create_index(
        "uq_organizations_slug", "organizations", ["slug"], unique=True,
    )


def _create_email_verification_tokens() -> None:
    op.create_table(
        "email_verification_tokens",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("account_id", sa.String(50), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("consumed_at", sa.BigInteger(), nullable=True),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("update_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name="email_verification_tokens_pkey"),
        sa.ForeignKeyConstraint(
            ["account_id"], ["accounts.id"], ondelete="CASCADE",
            name="email_verification_tokens_account_id_fkey",
        ),
    )
    op.create_index(
        "ix_email_verification_tokens_account_id", "email_verification_tokens",
        ["account_id"],
    )


def _create_organization_invitations() -> None:
    op.create_table(
        "organization_invitations",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("role_code", sa.String(50), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("invited_by", sa.String(50), nullable=True),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
        sa.Column("accepted_at", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False,
                  server_default=sa.text("'PENDING'")),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("update_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name="organization_invitations_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE",
            name="organization_invitations_organization_id_fkey",
        ),
    )
    op.create_index(
        "ix_organization_invitations_organization_id", "organization_invitations",
        ["organization_id"],
    )
    op.create_index(
        "ix_organization_invitations_email", "organization_invitations", ["email"],
    )


def downgrade() -> None:
    op.drop_index("uq_organizations_slug", table_name="organizations")
    op.drop_index(
        "ix_organization_invitations_email", table_name="organization_invitations",
    )
    op.drop_index(
        "ix_organization_invitations_organization_id", table_name="organization_invitations",
    )
    op.drop_table("organization_invitations")
    op.drop_index(
        "ix_email_verification_tokens_account_id", table_name="email_verification_tokens",
    )
    op.drop_table("email_verification_tokens")