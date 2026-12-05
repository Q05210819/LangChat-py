"""Organization profiles and per-organization feature flags (SaaS Wave 2-B)

Revision ID: 0027_organization_profiles_flags
Revises: 0026_signup_invitations
Create Date: 2026-12-05

Two tenant-scoped tables:

- ``organization_profiles``: display/contact/timezone attributes of one organization.
- ``organization_feature_flags``: per-organization feature overrides (enable/disable plus
  an optional numeric limit). The absence of a row means the deployment/plan default.

Both carry ``organization_id`` with a cascading foreign key. ``organization_profiles``
is unique per organization (one profile per tenant); ``organization_feature_flags`` is
unique per (organization, feature_key). Pure DDL, so offline ``--sql`` is identical.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0027_organization_profiles_flags"
down_revision: str | Sequence[str] | None = "0026_signup_invitations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "organization_profiles",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=True),
        sa.Column("contact_email", sa.String(254), nullable=True),
        sa.Column("contact_phone", sa.String(50), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=True),
        sa.Column("locale", sa.String(20), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("update_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name="organization_profiles_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE",
            name="organization_profiles_organization_id_fkey",
        ),
        sa.UniqueConstraint(
            "organization_id", name="uq_organization_profiles_organization_id",
        ),
    )

    op.create_table(
        "organization_feature_flags",
        sa.Column("id", sa.String(50), nullable=False),
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("feature_key", sa.String(100), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False,
                  server_default=sa.text("false")),
        sa.Column("limit_value", sa.Integer(), nullable=True),
        sa.Column("creator", sa.String(50), nullable=True),
        sa.Column("updater", sa.String(50), nullable=True),
        sa.Column("create_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.Column("update_time", sa.BigInteger(), nullable=False,
                  server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name="organization_feature_flags_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE",
            name="organization_feature_flags_organization_id_fkey",
        ),
        sa.UniqueConstraint(
            "organization_id", "feature_key",
            name="uq_organization_feature_flags_organization_id_feature_key",
        ),
    )
    op.create_index(
        "ix_organization_feature_flags_organization_id",
        "organization_feature_flags", ["organization_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_organization_feature_flags_organization_id",
        table_name="organization_feature_flags",
    )
    op.drop_table("organization_feature_flags")
    op.drop_table("organization_profiles")