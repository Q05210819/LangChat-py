"""Business datasource configuration

Revision ID: 0009_datasource
Revises: 0008_mcp
Create Date: 2026-12-01

Explicit DDL mirroring app/analysis/entities.py. Passwords are not stored here: the row
points at an encrypted ``credentials`` record, which is deleted together with the
datasource by the service layer.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_datasource"
down_revision: str | Sequence[str] | None = "0008_mcp"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDIT_COLUMNS = (
    sa.Column("creator", sa.String(50), nullable=True),
    sa.Column("updater", sa.String(50), nullable=True),
    sa.Column("create_time", sa.BigInteger(), nullable=False),
    sa.Column("update_time", sa.BigInteger(), nullable=False),
)


def upgrade() -> None:
    op.create_table(
        "aigc_datasource",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("db_type", sa.String(20), nullable=False),
        sa.Column("host", sa.String(255), nullable=False),
        sa.Column("port", sa.Integer(), nullable=True),
        sa.Column("database_name", sa.String(200), nullable=False),
        sa.Column("url", sa.String(1000), nullable=False),
        sa.Column("username", sa.String(200), nullable=False),
        sa.Column("credential_id", sa.String(50), nullable=True),
        sa.Column("schema_name", sa.String(200), nullable=False),
        sa.Column("structure_json", sa.Text(), nullable=False),
        sa.Column("remark", sa.String(1000), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_datasource_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"],
            name="aigc_datasource_organization_id_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"], ["credentials.id"],
            name="aigc_datasource_credential_id_fkey", ondelete="SET NULL",
        ),
    )
    op.create_index(
        "ix_aigc_datasource_organization_id", "aigc_datasource", ["organization_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_aigc_datasource_organization_id", table_name="aigc_datasource")
    op.drop_table("aigc_datasource")
