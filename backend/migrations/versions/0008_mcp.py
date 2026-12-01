"""MCP server configuration

Revision ID: 0008_mcp
Revises: 0007_skills
Create Date: 2026-12-01

Explicit DDL mirroring app/mcp/entities.py. Rows hold connection parameters only; the
runtime opens a fresh session per run, so there is no cached credential state to migrate.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_mcp"
down_revision: str | Sequence[str] | None = "0007_skills"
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
        "aigc_mcp",
        sa.Column("organization_id", sa.String(50), nullable=False),
        sa.Column("uuid", sa.String(100), nullable=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("transport", sa.String(20), nullable=False),
        sa.Column("sse_url", sa.String(1000), nullable=True),
        sa.Column("headers", sa.Text(), nullable=True),
        sa.Column("mcp_json", sa.Text(), nullable=True),
        sa.Column("docker_image", sa.String(500), nullable=True),
        sa.Column("docker_host", sa.String(500), nullable=True),
        sa.Column("site_url", sa.String(1000), nullable=True),
        sa.Column("cover_url", sa.String(1000), nullable=True),
        sa.Column("tags", sa.Text(), nullable=True),
        sa.Column("authorized", sa.Boolean(), nullable=False),
        sa.Column("timeout", sa.Integer(), nullable=True),
        sa.Column("id", sa.String(50), nullable=False),
        *AUDIT_COLUMNS,
        sa.PrimaryKeyConstraint("id", name="aigc_mcp_pkey"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="aigc_mcp_organization_id_fkey",
        ),
    )
    op.create_index("ix_aigc_mcp_organization_id", "aigc_mcp", ["organization_id"])


def downgrade() -> None:
    op.drop_index("ix_aigc_mcp_organization_id", table_name="aigc_mcp")
    op.drop_table("aigc_mcp")
